"""
plugins/bsetting.py — /botsettings admin panel (also /botsetting, /bsetting, /bsettings).

Flow
----
  /botsettings          → main panel   (Set Channel, Set Variables, Maintenance, Close)
  Set Channel           → Log Channel / Force Sub / News Channel / Back
  Set Variables         → Cookies / Sudo / Premium User / Helper Token / Pricing / Back
  Log / News Channel    → Variable + Description + Current Value  (SET / RESET / BACK)
  Force Sub             → same, plus CUSTOM MESSAGE / CUSTOM BUTTON
  Cookies               → YouTube / Instagram / Facebook / Pinterest Cookies / Back
  <Platform> Cookies    → Variable + Description + Current Value  (SET / RESET / BACK)
                          SET waits for the cookies.txt file or pasted base64 (handlers at the bottom of this file)
  Sudo                  → sudo users: permanent, full admin access (SET / RESET / BACK)
  Premium User          → timed premium users: skip Force Sub + work during maintenance
                          (SET "ID 7d" / REMOVE / BACK)
  Helper Token          → Hyper-DL guide + Add Tokens / Remove Token / View Tokens / Verify Tokens /
                          Leech Dump Chat / Reset Tokens / Back
  Pricing               → the plans of the pricing website and /plans: list, ADD PLAN, edit a field,
                          ENABLE / DISABLE, UP / DOWN, DELETE, RESET (back to the example plans)
  Maintenance           → True / Back  (True = bot under maintenance)

Saved values live in helpers/settings_store.py and are applied on top of config.py, so
the rest of the bot (force sub, log channel, /start news link, admin checks) picks them up.
The Force Sub check itself is in helpers/force_sub.py.

Also in this file
-----------------
  * the maintenance gate (runs before every other handler, group -3)
  * the cookies upload handlers (document / pasted COOKIES_B64) and the /cancel command for them
  * admin_filter (ADMIN_IDS only), reused by plugins/xsettings.py for /stats and /broadcast

Force-sub settings
------------------
  force_sub     saved from /botsettings → Set Channel → Force Sub
                (FORCE_SUB_CHANNEL from the environment is used when nothing is saved)
  fsub_text     saved from … → Force Sub → Custom Message
  fsub_button   saved from … → Force Sub → Custom Button  ("NAME | link", one per line)
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import time
from contextlib import suppress

import aiohttp
from pyrogram import Client, StopPropagation, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services import variables as config
from services import database as cookies_store
from services import database as store
from services import telegram as messages
from services import telegram as panel
from services.database import DEFAULT_NEWS_CHANNEL, is_staff
from services.telegram import channel, int_or_str, parse_buttons
from services.telegram import sc as _sc
from webapps import plans as plan_lib

log = logging.getLogger("bot")


# ── permission checks (admins from ADMIN_IDS + sudo users) ───────────────────

def is_admin(_, __, message: Message) -> bool:
    """ADMIN_IDS only (sudo users are not included). Used for the cookies upload and,
    through plugins/xsettings.py, for /stats and /broadcast."""
    return bool(message.from_user) and message.from_user.id in config.ADMIN_IDS


admin_filter = filters.create(is_admin)


async def _require_message(client: Client, message: Message) -> bool:
    if message.from_user and is_staff(message.from_user.id):
        return True
    await panel.show(client, message, messages.NOT_ADMIN, panel.back_keyboard())
    return False


async def _require_callback(query: CallbackQuery) -> bool:
    if query.from_user and is_staff(query.from_user.id):
        return True
    await query.answer(messages.NOT_ADMIN, show_alert=True)
    return False


async def _bot_api_send(chat_id, text: str) -> None:
    """Post through the Bot API over HTTP (same way helpers/log_channel.py does), so the
    check does not depend on Pyrogram resolving the channel. Raises on failure."""
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    async with aiohttp.ClientSession() as http:
        async with http.post(url, json={"chat_id": chat_id, "text": text},
                             timeout=aiohttp.ClientTimeout(total=30)) as resp:
            data = await resp.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or "Bot API error")


# ═════════════════════════════════════════════════════════════════════════════
#  /botsettings panel
# ═════════════════════════════════════════════════════════════════════════════


# user_id -> setting key they're currently typing a value for
_pending: dict[int, str] = {}
# user_id -> (chat_id, message_id, reply_to_message_id) of the Set prompt they are answering
_prompt: dict[int, tuple[int, int, int | None]] = {}
# user_id -> (chat_id, message_id) of the cookies Set screen they are answering
_ck_prompt: dict[int, tuple[int, int]] = {}

# Settings handled by the bset: callbacks (SET / RESET / BACK screens)
_LABELS: dict[str, str] = {
    "log_channel":  "Log Channel",
    "news_channel": "News Channel",
    "sudo":         "Sudo Users",
}

# Variable name + description shown on the detail screen of the channel settings.
# Some texts have their line breaks written out ("\n") on purpose: Telegram makes a bubble
# a few pixels wider when its longest line is a paragraph of its own than when the same
# line comes from automatic wrapping, and this keeps all these screens the same width.
_VARS: dict[str, dict] = {
    "log_channel":  {"var": "LOG_CHANNEL",
                     "desc": "Channel where the bot sends its logs."},
    "news_channel": {"var": "NEWS_CHANNEL",
                     "desc": "Channel linked in\nthe /start message so users can\nfollow the latest updates."},
}

# True/False variables (only Maintenance here). Their detail screen shows the variable name,
# description, current value and a True / False toggle + Back.
_BOOL_VARS: dict[str, dict] = {
    "maintenance": {
        "var":     "MAINTENANCE_MODE",
        "desc":    """When True the bot is under maintenance: only admins (ADMIN_IDS), sudo and premium users can use it, """
                   """normal users only get "This bot is under maintenance." Default: False.""",
        "default": False,
    },
}

# Hint shown in the Set-value prompt for each key
_HINTS: dict[str, str] = {
    "log_channel":  "Send the numeric channel ID (e.g. -1001234567890) or username (@mychannel). Send `none` to clear.",
    "news_channel": "Send the channel username (@mychannel) or invite link. Send `none` to go back to the default (" + DEFAULT_NEWS_CHANNEL + ").",
    "sudo":         (
        # Line breaks written out on purpose: "user ID to make that user SUDO" is a paragraph of its
        # own about as wide as the Log Channel screen's longest line, so this bubble gets the same
        # full width as that screen.
        "Send a numeric Telegram\n"
        "user ID to make that user SUDO\n"
        "(permanent, full access to\n"
        "every command, including /botsettings).\n"
        "For timed access to /settings and the premium features use Premium User instead.\n"
        "Send `remove <user_id>` to revoke.\n\n"
        "Example: `123456789` or `remove 123456789`"
    ),
}

# Force Sub screens (handled by the fsub: callbacks): key -> (label, hint)
_FSUB_ITEMS: dict[str, tuple[str, str]] = {
    "force_sub": (
        "Force Sub",
        "Send the numeric channel ID (e.g. -1001234567890) or username (@mychannel). "
        "The bot must be an admin of that channel.\n"
        "Send `none` to clear.",
    ),
    "fsub_text": (
        "Custom Message",
        "Send the message users will see when they have not joined the Force Sub channel.\n"
        "Send `none` to go back to the default message.",
    ),
    "fsub_button": (
        "Custom Button",
        "Send the button as  NAME | link  (one button per line).\n\n"
        "Example:\nDISCUSS | https://t.me/shinchan_discuss\n\n"
        "Send `none` to remove it.",
    ),
}

def _btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(_sc(label), callback_data=data)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _fmt(value) -> str:
    if value is None or value == "":
        return "not set"
    return str(value)


def _bool_value(key: str) -> bool:
    return store.get_maintenance()


def _bool_detail_text(key: str) -> str:
    """Variable / Description / Current Value screen for a True/False variable."""
    v = _BOOL_VARS[key]
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"Current Value: {_bool_value(key)}\n\n"
        "Choose a valid value for the above Var"
    )


def _bool_keyboard(key: str) -> InlineKeyboardMarkup:
    # one toggle button that shows the value a tap will set (False while it is True,
    # True while it is False), then Back
    turn_on = not _bool_value(key)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(str(turn_on), callback_data=f"bset:setbool:{key}:{int(turn_on)}")],
        [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="bset:back")],
    ])


def _on_off(flag: bool) -> str:
    return "ON" if flag else "OFF"


def _set_or_not(value) -> str:
    return "SET" if value else "NOT SET"


def _settings_text() -> str:
    """Main panel text (same style as the Set Channel screen)."""
    return (
        "Variable: BOT_SETTINGS\n\n"
        "Description: Manage the channels, variables (cookies, sudo and premium users) "
        "and maintenance mode of this bot from one place.\n\n"
        "Tap a button below to configure\n"
        "a setting."
    )


def _settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ ᴄʜᴀɴɴᴇʟ",   "bset:setch")],
        [_btn("ꜱᴇᴛ ᴠᴀʀɪᴀʙʟᴇꜱ", "bset:setvar")],
        [_btn(f"ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ: {_on_off(store.get_maintenance())}", "bset:boolview:maintenance")],
        [_btn("ᴄʟᴏꜱᴇ",         "bset:close")],
    ])


# ── Set Variables screen: String Session / Sudo / Premium User / Private Links ──

_SET_VARIABLES_TEXT = (
    "Variable: SET_VARIABLES\n\n"
    "Description: Manage the cookies, sudo users, premium users, helper tokens and pricing plans of this bot.\n\n"
    "Choose the variable you want to set."
)


def _vars_text() -> str:
    return _SET_VARIABLES_TEXT


def _vars_keyboard() -> InlineKeyboardMarkup:
    """One full-width button per variable (plain names, the values are shown inside each screen)."""
    return InlineKeyboardMarkup([
        [_btn("ᴄᴏᴏᴋɪᴇꜱ",       "bset:cookies")],
        [_btn("ꜱᴜᴅᴏ",          "bset:view:sudo")],
        [_btn("ᴘʀᴇᴍɪᴜᴍ ᴜꜱᴇʀ", "bset:pview")],
        [_btn("ʜᴇʟᴘᴇʀ ᴛᴏᴋᴇɴ",  "bset:hview")],
        [_btn("ᴘʀɪᴄɪɴɢ",       "bset:plview")],
        [_btn("ʙᴀᴄᴋ",          "bset:back")],
    ])


async def _edit_panel(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Edit the panel message in place; tapping a screen that is already shown is not an error."""
    with suppress(MessageNotModified):
        await query.message.edit_text(text, reply_markup=markup)


# ── Cookies screens: Cookies → <Platform> Cookies → SET / RESET / BACK ───────
# platform key -> (name, variable, what the cookies are used for, button label)
_COOKIE_PLATFORMS: dict[str, tuple[str, str, str, str]] = {
    "youtube":   ("YouTube",   "YOUTUBE_COOKIES",
                  "cookies.txt (Netscape format) that yt-dlp uses for age-restricted and member-only YouTube videos.",
                  "ʏᴏᴜᴛᴜʙᴇ ᴄᴏᴏᴋɪᴇꜱ"),
    "instagram": ("Instagram", "INSTAGRAM_COOKIES",
                  "cookies.txt (Netscape format) that yt-dlp uses for private and login-required Instagram posts and reels.",
                  "ɪɴꜱᴛᴀɢʀᴀᴍ ᴄᴏᴏᴋɪᴇꜱ"),
    "facebook":  ("Facebook",  "FACEBOOK_COOKIES",
                  "cookies.txt (Netscape format) that yt-dlp uses for private and login-required Facebook videos.",
                  "ꜰᴀᴄᴇʙᴏᴏᴋ ᴄᴏᴏᴋɪᴇꜱ"),
    "pinterest": ("Pinterest", "PINTEREST_COOKIES",
                  "cookies.txt (Netscape format) that yt-dlp uses for Pinterest videos that need a login.",
                  "ᴘɪɴᴛᴇʀᴇꜱᴛ ᴄᴏᴏᴋɪᴇꜱ"),
}


def _cookie_is_set(platform: str) -> bool:
    return os.path.exists(config.COOKIE_FILES[platform])


def _cookies_text() -> str:
    return (
        "Variable: COOKIES\n\n"
        "Description: Manage the cookies this bot uses to download from YouTube, Instagram, "
        "Facebook and Pinterest.\n\n"
        "Choose the cookies you want to set."
    )


def _cookies_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"bset:ckview:{key}")]
            for key, (_, _, _, label) in _COOKIE_PLATFORMS.items()]
    rows.append([_btn("ʙᴀᴄᴋ", "bset:setvar")])
    return InlineKeyboardMarkup(rows)


def _cookie_detail_text(platform: str) -> str:
    _, var, desc, _ = _COOKIE_PLATFORMS[platform]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_set_or_not(_cookie_is_set(platform)).lower()}\n\n"
        "Choose an action below."
    )


def _cookie_detail_keyboard(platform: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",   f"bset:ckset:{platform}")],
        [_btn("ʀᴇꜱᴇᴛ", f"bset:ckreset:{platform}")],
        [_btn("ʙᴀᴄᴋ",  "bset:cookies")],
    ])


def _cookie_set_text(platform: str) -> str:
    _, var, desc, _ = _COOKIE_PLATFORMS[platform]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_set_or_not(_cookie_is_set(platform)).lower()}\n\n"
        "Send the cookies.txt file as a document, or paste its base64 text."
    )


def _cookie_input_keyboard(platform: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", f"bset:ckview:{platform}")]])


_SET_CHANNEL_TEXT = (
    "Variable: SET_CHANNEL\n\n"
    "Description: Manage the log channel, force sub channel and news channel used by this bot.\n\n"
    "Choose the channel you want to set."
)


def _set_channel_keyboard() -> InlineKeyboardMarkup:
    """Log Channel / Force Sub / News Channel / Back."""
    return InlineKeyboardMarkup([
        [_btn(f"ʟᴏɢ ᴄʜᴀɴɴᴇʟ: {_set_or_not(config.LOG_CHANNEL)}",                    "bset:view:log_channel")],
        [_btn(f"ꜰᴏʀᴄᴇ ꜱᴜʙ: {_set_or_not(channel())}",                               "fsub:menu")],
        [_btn(f"ɴᴇᴡꜱ ᴄʜᴀɴɴᴇʟ: {'DEFAULT' if store.get('news_channel') == DEFAULT_NEWS_CHANNEL else 'CUSTOM'}", "bset:view:news_channel")],
        [_btn("ʙᴀᴄᴋ",                                                               "bset:back")],
    ])


def _back_target(key: str) -> str:
    """Log / News channel screens go back to Set Channel; Session / Sudo go to Set Variables."""
    return "bset:setch" if key in ("log_channel", "news_channel") else "bset:setvar"


def _current_value(key: str) -> str:
    """Value shown on a detail screen (the effective one: saved value, else the env var)."""
    if key == "log_channel":
        return _fmt(config.LOG_CHANNEL)
    if key == "news_channel":
        return _fmt(config.NEWS_CHANNEL_URL)
    return _fmt(store.get(key))


def _detail_text(key: str) -> str:
    """Text of the SET / RESET / BACK screen (log channel, news channel, sudo)."""
    if key in _VARS:
        v = _VARS[key]
        return (
            f"Variable: {v['var']}\n\n"
            f"Description: {v['desc']}\n\n"
            f"Current Value: {_current_value(key)}\n\n"
            + v.get("last", "Choose the channel you want to\nset for the above Var.")
        )
    # Sudo Users: same Variable / Description / Current Value / closing line layout as the other
    # screens. The closing line is split after "configure" (a paragraph of its own, as wide as the
    # Log Channel screen's "Choose the channel you want to" line) so the bubble gets the same width.
    sudo_users = store.get_sudo_users()
    current = (
        "\n" + "\n".join(f"• `{uid}`" for uid in sudo_users)
        if sudo_users else " none"
    )
    return (
        "Variable: SUDO_USERS\n\n"
        "Description: Users with permanent, full admin access to every command of this bot "
        "(including /botsettings). Admins from ADMIN_IDS always keep access.\n\n"
        f"Current Value:{current}\n\n"
        "Tap a button below to configure\n"
        "a setting."
    )


def _log_set_text() -> str:
    """Log Channel 'Set' prompt: same layout/size as the detail screen
    (Variable / Description / Current Value / one closing instruction)."""
    v = _VARS["log_channel"]
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"Current Value: {_current_value('log_channel')}\n\n"
        "Send the channel ID (e.g. -1001234567890) or @username."
    )


def _news_set_text() -> str:
    """News Channel 'Set' prompt: same layout as the Log Channel one
    (Variable / Description / Current Value / closing line).

    Telegram balances the lines of a wrapped paragraph, so a long paragraph ends up
    narrower than the bubble limit. The bubble only gets full width when some line is
    a short paragraph of its own that is almost as wide as the limit - on the Log Channel
    screen that is the Current Value line. Here it is the first line of the closing
    instruction ("Choose the channel you want to"), put on its own line on purpose."""
    v = _VARS["news_channel"]
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"Current Value: {_current_value('news_channel')}\n\n"
        "Choose the channel you want to\n"
        "set for the above Var."
    )


def _detail_keyboard(key: str) -> InlineKeyboardMarkup:
    """SET / RESET / BACK buttons shown after tapping a setting."""
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",   f"bset:set:{key}")],
        [_btn("ʀᴇꜱᴇᴛ", f"bset:reset:{key}")],
        [_btn("ʙᴀᴄᴋ",  _back_target(key))],
    ])


def _input_keyboard(key: str) -> InlineKeyboardMarkup:
    """Shown while waiting for the admin to type a new value."""
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", _back_target(key))]])


# ── Premium User screens (timed premium) ─────────────────────────────────────

_PREMIUM_SET_HINT = (
    "Send the user ID and the time, separated by a space.\n\n"
    "Example: `7266587416 7d`\n\n"
    "Time units: m = minutes, h = hours, d = days, w = weeks, mo = months, y = years."
)
_PREMIUM_REMOVE_HINT = (
    "Send the user ID to remove premium from.\n\n"
    "Example: `7266587416`"
)

_UNIT_SECONDS = {
    "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400,
    "mo": 30 * 86400, "y": 365 * 86400,
}


def _parse_duration(raw: str) -> int | None:
    """'7d' -> 604800 seconds, '12h', '30m', '2w', '1mo', '1y'. None if invalid."""
    m = re.fullmatch(r"(\d+)\s*(s|m|h|d|w|mo|y)", raw.strip().lower())
    if not m:
        return None
    seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    return seconds if 0 < seconds <= 20 * 365 * 86400 else None


def _left(end: float) -> str:
    """Time remaining as '6d 23h', '5h 10m' or '12m'."""
    secs = max(0, int(end - time.time()))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{max(m, 1)}m"


def _premium_text() -> str:
    users = store.get_timed_premium()
    current = (
        "\n".join(f"• `{uid}` - {_left(end)} left"
                  for uid, end in sorted(users.items(), key=lambda kv: kv[1]))
        if users else "none"
    )
    return (
        "Variable: PREMIUM_USER\n\n"
        "Description: Users with temporary Premium access: they skip the Force Sub check "
        "and can still use the bot while maintenance mode is on. It ends automatically "
        "when the time is over. (Sudo users have full access and never expire.)\n\n"
        f"Current Value:\n{current}\n\n"
        "Choose an action below."
    )


def _premium_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",    "bset:pset")],
        [_btn("ʀᴇᴍᴏᴠᴇ", "bset:prem")],
        [_btn("ʙᴀᴄᴋ",   "bset:setvar")],
    ])


def _premium_input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", "bset:pview")]])


async def _input_premium(message: Message, key: str, value: str) -> None:
    """Admin typed 'USER_ID 7d' (premium_set) or 'USER_ID' (premium_remove)."""
    user_id = message.from_user.id
    parts = value.split()

    if key == "premium_set":
        target = int(parts[0]) if len(parts) == 2 and parts[0].isdigit() else None
        seconds = _parse_duration(parts[1]) if len(parts) == 2 else None
        if target is None or seconds is None:
            await message.reply_text(
                "Invalid format. Send the user ID and the time, like:\n`7266587416 7d`",
                reply_markup=_premium_input_keyboard(), quote=True,
            )
            return                                  # stay in "waiting for value" mode
        end = store.set_timed_premium(target, seconds)
        result = f"User `{target}` is now premium for {_left(end)}."
    else:
        if len(parts) != 1 or not parts[0].isdigit():
            await message.reply_text(
                "Invalid user ID. Send a numeric Telegram user ID.",
                reply_markup=_premium_input_keyboard(), quote=True,
            )
            return
        target = int(parts[0])
        removed = store.remove_timed_premium(target)
        result = (f"Premium removed from user `{target}`." if removed
                  else f"User `{target}` has no active premium.")

    _pending.pop(user_id, None)
    await message.reply_text(
        result + "\n\n" + _premium_text(),
        reply_markup=_premium_keyboard(), quote=True,
    )


# ── Pricing screens (Set Variables → Pricing) ────────────────────────────────
# Pricing            → one button per plan + ADD PLAN / RESET / BACK
# <plan>             → NAME / PRICE / CURRENCY / DURATION / FEATURES / BADGE, ENABLE / DISABLE,
#                      UP / DOWN, DELETE, BACK
# The plans are saved in the settings store (key "plans", see services/database.py). The pricing
# website (webapps/) reads that same document, so changes show up there within a few seconds.
# Plan names and features are the admin's own text, so these screens are sent as plain text.

_PRICING_ACTIONS = {
    "plview", "pladd", "plopen", "plfld", "pltog", "plup", "pldn", "pldel", "pldelok", "plreset", "plresetok",
}

# user_id -> (plan id, field) the admin is typing a new value for
_plan_ctx: dict[int, tuple[str, str]] = {}

# field -> (button label, variable, description, what to send)
_PLAN_FIELDS: dict[str, tuple[str, str, str, str]] = {
    "name":     ("ɴᴀᴍᴇ",     "PLAN_NAME",     "Name shown on the plan card.",
                 "Send the new name (up to 30 characters).\n\nExample: Pro"),
    "price":    ("ᴘʀɪᴄᴇ",    "PLAN_PRICE",    "Price of the plan, in the plan's currency.",
                 "Send the new price.\n\nExample: 299 or 149.50"),
    "currency": ("ᴄᴜʀʀᴇɴᴄʏ", "PLAN_CURRENCY", "3-letter currency code. Default: INR.",
                 "Send the currency code.\n\nExample: INR, USD or EUR"),
    "duration": ("ᴅᴜʀᴀᴛɪᴏɴ", "PLAN_DURATION", "How long premium lasts after the plan is approved (same format as Premium User).",
                 "Send the time.\n\nExample: 30d\n\nTime units: m = minutes, h = hours, d = days, w = weeks, mo = months, y = years."),
    "features": ("ꜰᴇᴀᴛᴜʀᴇꜱ", "PLAN_FEATURES", "Lines listed on the plan card (one feature per line, up to 10).",
                 "Send the features, one per line.\n\nExample:\nSkips the Force Sub check\nWorks during maintenance\n\nSend none to clear them."),
    "badge":    ("ʙᴀᴅɢᴇ",    "PLAN_BADGE",    "Small label on the card, like Popular. A plan with a badge is highlighted on the website.",
                 "Send the badge text (up to 20 characters).\n\nExample: Popular\n\nSend none to remove it."),
}

_PLAN_ADD_HINT = (
    "Variable: PLAN_ADD\n\n"
    "Description: Add a new plan. It starts enabled; add its features and badge afterwards.\n\n"
    "Send:  Name | Price | Duration\n"
    "A 4th part sets the currency (default INR).\n\n"
    "Example: Gold | 499 | 60d\n"
    "Example: Gold | 9.99 | 30d | USD\n\n"
    "Time units: m = minutes, h = hours, d = days, w = weeks, mo = months, y = years.\n\n"
    "Your message is deleted as soon as it is read."
)


def _plan(plan_id: str) -> dict | None:
    return next((p for p in store.get_plans() if p["id"] == plan_id), None)


def _plan_summary(p: dict) -> str:
    return (
        f"{p['order']}. {p['name']} - {p['price']} {p['currency']} / {p['duration']} "
        f"[{_on_off(p['enabled'])}]" + (" (EXAMPLE)" if p["example"] else "")
    )


def _web_note() -> str:
    if not config.WEB_BASE_URL or not config.WEB_SECRET:
        return "not ready - set WEB_BASE_URL and WEB_SECRET (until then /plans is off)"
    return config.WEB_BASE_URL


def _pricing_text() -> str:
    plans = store.get_plans()
    current = "\n".join(_plan_summary(p) for p in plans) if plans else "none"
    return (
        "Variable: PRICING_PLANS\n\n"
        "Description: The plans shown on the pricing website and in /plans. Changes appear on the "
        "website within a few seconds. Plans marked EXAMPLE are placeholders: change them.\n\n"
        f"Current Value:\n{current}\n\n"
        f"Website: {_web_note()}\n\n"
        "Choose an action below."
    )


def _pricing_keyboard() -> InlineKeyboardMarkup:
    plans = store.get_plans()
    rows = [
        [InlineKeyboardButton(f"{'✅' if p['enabled'] else '⛔'} {p['name']}", callback_data=f"bset:plopen:{p['id']}")]
        for p in plans
    ]
    if len(plans) < plan_lib.MAX_PLANS:
        rows.append([_btn("ᴀᴅᴅ ᴘʟᴀɴ", "bset:pladd")])
    rows.append([_btn("ʀᴇꜱᴇᴛ", "bset:plreset")])
    rows.append([_btn("ʙᴀᴄᴋ", "bset:setvar")])
    return InlineKeyboardMarkup(rows)


def _pricing_input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", "bset:plview")]])


def _plan_field_value(p: dict, field: str) -> str:
    if field == "features":
        return "\n" + "\n".join(f"• {f}" for f in p["features"]) if p["features"] else "none"
    if field == "price":
        return str(p["price"])
    return _fmt(p[field])


def _plan_text(plan_id: str) -> str:
    p = _plan(plan_id)
    if not p:
        return _pricing_text()
    plans = store.get_plans()
    seconds = plan_lib.parse_duration(p["duration"]) or 0
    lines = [
        f"ID: {p['id']}",
        f"Name: {p['name']}",
        f"Price: {p['price']} {p['currency']}",
        f"Duration: {p['duration']} ({plan_lib.format_duration(seconds)})",
        f"Badge: {_fmt(p['badge'])}",
        f"Status: {'ENABLED' if p['enabled'] else 'DISABLED'}",
        f"Position: {p['order']} of {len(plans)}",
        "Features:" + (("\n" + "\n".join(f"• {f}" for f in p["features"])) if p["features"] else " none"),
    ]
    if p["example"]:
        lines.append("\nThis is an EXAMPLE plan: change it before you use it.")
    return (
        "Variable: PLAN\n\n"
        "Description: Tap a field to change it. DISABLE hides the plan from the website and from buyers.\n\n"
        "Current Value:\n" + "\n".join(lines) + "\n\n"
        "Choose an action below."
    )


def _plan_keyboard(plan_id: str) -> InlineKeyboardMarkup:
    p = _plan(plan_id)
    rows = [
        [_btn(_PLAN_FIELDS["name"][0], f"bset:plfld:{plan_id}:name"),
         _btn(_PLAN_FIELDS["price"][0], f"bset:plfld:{plan_id}:price")],
        [_btn(_PLAN_FIELDS["currency"][0], f"bset:plfld:{plan_id}:currency"),
         _btn(_PLAN_FIELDS["duration"][0], f"bset:plfld:{plan_id}:duration")],
        [_btn(_PLAN_FIELDS["features"][0], f"bset:plfld:{plan_id}:features"),
         _btn(_PLAN_FIELDS["badge"][0], f"bset:plfld:{plan_id}:badge")],
        [_btn("ᴅɪꜱᴀʙʟᴇ" if (p and p["enabled"]) else "ᴇɴᴀʙʟᴇ", f"bset:pltog:{plan_id}")],
        [_btn("▲ ᴜᴘ", f"bset:plup:{plan_id}"), _btn("▼ ᴅᴏᴡɴ", f"bset:pldn:{plan_id}")],
        [_btn("ᴅᴇʟᴇᴛᴇ", f"bset:pldel:{plan_id}")],
        [_btn("ʙᴀᴄᴋ", "bset:plview")],
    ]
    return InlineKeyboardMarkup(rows)


def _plan_field_prompt(plan_id: str, field: str) -> str:
    p = _plan(plan_id)
    _, var, desc, hint = _PLAN_FIELDS[field]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_plan_field_value(p, field) if p else 'none'}\n\n"
        f"{hint}\n\n"
        "Your message is deleted as soon as it is read."
    )


def _plan_confirm(text: str, ok_data: str, back_data: str) -> tuple[str, InlineKeyboardMarkup]:
    return text, InlineKeyboardMarkup([[_btn("ᴄᴏɴꜰɪʀᴍ", ok_data)], [_btn("ʙᴀᴄᴋ", back_data)]])


async def _edit_plain(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    with suppress(MessageNotModified):
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.DISABLED)


async def _pricing_action(query: CallbackQuery, action: str, key: str | None) -> None:
    """Every bset:pl* button (the callback has already left any half-finished Set)."""
    user_id = query.from_user.id
    plan_id, _, field = (key or "").partition(":")
    where = (query.message.chat.id, query.message.id, None)

    if action == "plview":
        await _edit_plain(query, _pricing_text(), _pricing_keyboard())
        await query.answer()
        return

    if action == "pladd":
        if len(store.get_plans()) >= plan_lib.MAX_PLANS:
            await query.answer(f"At most {plan_lib.MAX_PLANS} plans. Delete one first.", show_alert=True)
            return
        _pending[user_id] = "plan_add"
        _prompt[user_id] = where
        await _edit_plain(query, _PLAN_ADD_HINT, _pricing_input_keyboard())
        await query.answer()
        return

    if action == "plreset":
        text, markup = _plan_confirm(
            "Variable: PRICING_PLANS\n\nReset to the three example plans (Basic, Pro, Ultra)? "
            "Every plan you have now is replaced. Orders that were already placed are not affected.",
            "bset:plresetok", "bset:plview",
        )
        await _edit_plain(query, text, markup)
        await query.answer()
        return

    if action == "plresetok":
        store.reset_plans()
        await _edit_plain(query, "Plans reset to the examples.\n\n" + _pricing_text(), _pricing_keyboard())
        await query.answer("Plans reset.")
        return

    plan = _plan(plan_id)
    if not plan:
        await _edit_plain(query, "That plan no longer exists.\n\n" + _pricing_text(), _pricing_keyboard())
        await query.answer()
        return

    if action == "plopen":
        await _edit_plain(query, _plan_text(plan_id), _plan_keyboard(plan_id))
        await query.answer()
        return

    if action == "plfld":
        if field not in _PLAN_FIELDS:
            await query.answer()
            return
        _pending[user_id] = "plan_edit"
        _plan_ctx[user_id] = (plan_id, field)
        _prompt[user_id] = where
        await _edit_plain(
            query, _plan_field_prompt(plan_id, field),
            InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", f"bset:plopen:{plan_id}")]]),
        )
        await query.answer()
        return

    plans = store.get_plans()
    index = next(i for i, p in enumerate(plans) if p["id"] == plan_id)

    if action == "pltog":
        plans[index]["enabled"] = not plans[index]["enabled"]
        store.save_plans(plans)
        await _edit_plain(query, _plan_text(plan_id), _plan_keyboard(plan_id))
        await query.answer("Plan enabled." if plans[index]["enabled"] else "Plan disabled.")
        return

    if action in ("plup", "pldn"):
        other = index - 1 if action == "plup" else index + 1
        if not 0 <= other < len(plans):
            await query.answer("Already first." if action == "plup" else "Already last.")
            return
        plans[index], plans[other] = plans[other], plans[index]
        store.save_plans(plans)
        await _edit_plain(query, _plan_text(plan_id), _plan_keyboard(plan_id))
        await query.answer("Moved.")
        return

    if action == "pldel":
        text, markup = _plan_confirm(
            f"Variable: PLAN\n\nDelete the plan {plan['name']}? Orders that were already placed are not affected.",
            f"bset:pldelok:{plan_id}", f"bset:plopen:{plan_id}",
        )
        await _edit_plain(query, text, markup)
        await query.answer()
        return

    if action == "pldelok":
        store.save_plans([p for p in plans if p["id"] != plan_id])
        await _edit_plain(query, f"Plan {plan['name']} deleted.\n\n" + _pricing_text(), _pricing_keyboard())
        await query.answer("Plan deleted.")
        return

    await query.answer()


async def _input_plan(client: Client, message: Message, key: str, value: str) -> None:
    """Admin typed a new plan (plan_add) or the new value of one field (plan_edit).

    The typed message is deleted after reading and the Set prompt is edited into the result. A value that
    is not valid keeps the prompt open with the reason, so the admin can simply send it again."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    prompt = _prompt.get(user_id)

    with suppress(Exception):
        await message.delete()

    def finish() -> None:
        _pending.pop(user_id, None)
        _prompt.pop(user_id, None)
        _plan_ctx.pop(user_id, None)

    if key == "plan_add":
        plans = store.get_plans()
        plan, error = plan_lib.parse_new_plan(value, plans)
        if error:
            await _show_in_prompt(client, chat_id, prompt, f"⚠️ {error}\n\n{_PLAN_ADD_HINT}", _pricing_input_keyboard())
            return
        plans.append(plan)
        store.save_plans(plans)
        finish()
        await _show_in_prompt(client, chat_id, prompt, f"✅ Plan {plan['name']} added.\n\n" + _plan_text(plan["id"]),
                              _plan_keyboard(plan["id"]))
        return

    ctx = _plan_ctx.get(user_id)
    plan = _plan(ctx[0]) if ctx else None
    if not ctx or not plan:
        finish()
        await _show_in_prompt(client, chat_id, prompt, "That plan no longer exists.\n\n" + _pricing_text(), _pricing_keyboard())
        return

    plan_id, field = ctx
    new_value, error = plan_lib.validate_field(field, value)
    if error:
        await _show_in_prompt(
            client, chat_id, prompt, f"⚠️ {error}\n\n" + _plan_field_prompt(plan_id, field),
            InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", f"bset:plopen:{plan_id}")]]),
        )
        return

    plans = store.get_plans()
    for p in plans:
        if p["id"] == plan_id:
            p[field] = new_value
            p["example"] = False                 # the admin has worked on it: no longer a placeholder
    store.save_plans(plans)
    finish()
    await _show_in_prompt(client, chat_id, prompt, f"✅ {field.capitalize()} updated.\n\n" + _plan_text(plan_id),
                          _plan_keyboard(plan_id))


# ── Helper Token screens (Hyper-DL) ──────────────────────────────────────────
# Helper Token → Add Tokens / Remove Token / View Tokens / Verify Tokens / Leech Dump Chat /
#                Reset Tokens / Back

_HELPER_GUIDE = (
    "⚡️ H Y P E R - D L   G U I D E\n\n"
    "□ Variable:\n"
    "    HELPER_TOKENS = \"\"\n"
    "    • Format : bot_token1 bot_token2 bot_token3... ♾\n\n"
    "□ Requirements:\n"
    "     1. Make sure all the Bot Tokens are Admin in LEECH_DUMP_CHAT\n"
    "     2. LEECH_DUMP_CHAT is mandatory for this to work\n"
    "     3. It is Hyper Download, not for Upload\n"
    "     4. Same Bot Token can be Used in multiple bots for Helper Bot, not for any other Bot !\n\n"
    "□ Mechanism:\n"
    "   \n"
    "It works on Multi Part Download via All Bot Token, with Load Balancing to concurrent "
    "download to increase Speed, 8 Bot Tokens increase upto 48MB/s"
)

_HELPER_TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")
_HELPER_SHOW_MAX = 40            # lines shown in the list / verify screens (Telegram's 4096 character limit)


def _mask_token(token: str) -> str:
    """123456789:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx -> 123456789:AAFx…xxxx"""
    bot_id, _, secret = token.partition(":")
    return f"{bot_id}:{secret[:4]}…{secret[-4:]}" if secret else token


def _all_helper_tokens() -> list[str]:
    """Environment tokens first, then the ones added from the panel (same order as config.HELPER_TOKENS)."""
    return list(config.HELPER_TOKENS)


def _split_tokens(raw: str) -> list[str]:
    return [t for t in re.split(r"[\s,]+", raw.strip()) if t]


def _dump_chat_value() -> str:
    return _fmt(config.LEECH_DUMP_CHAT or None)


def _helper_text() -> str:
    tokens = _all_helper_tokens()
    return (
        _HELPER_GUIDE
        + "\n\n□ Current Value:\n"
        f"    HELPER_TOKENS: {len(tokens)} token(s)\n"
        f"    LEECH_DUMP_CHAT: {_dump_chat_value()}"
    )


def _helper_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴀᴅᴅ ᴛᴏᴋᴇɴꜱ",       "bset:hadd")],
        [_btn("ʀᴇᴍᴏᴠᴇ ᴛᴏᴋᴇɴ",     "bset:hrem")],
        [_btn("ᴠɪᴇᴡ ᴛᴏᴋᴇɴꜱ",      "bset:hlist")],
        [_btn("ᴠᴇʀɪꜰʏ ᴛᴏᴋᴇɴꜱ",    "bset:hverify")],
        [_btn("ʟᴇᴇᴄʜ ᴅᴜᴍᴘ ᴄʜᴀᴛ",   "bset:hdump")],
        [_btn("ʀᴇꜱᴇᴛ ᴛᴏᴋᴇɴꜱ",     "bset:hreset")],
        [_btn("ʙᴀᴄᴋ",             "bset:setvar")],
    ])


def _helper_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", "bset:hview")]])


def _helper_numbered(tokens: list[str]) -> str:
    env = set(store.get_env_helper_tokens())
    lines = [
        f"{i}. `{_mask_token(t)}`" + ("  (env)" if t in env else "")
        for i, t in enumerate(tokens[:_HELPER_SHOW_MAX], 1)
    ]
    if len(tokens) > _HELPER_SHOW_MAX:
        lines.append(f"…and {len(tokens) - _HELPER_SHOW_MAX} more")
    return "\n".join(lines) if lines else "none"


def _helper_list_text() -> str:
    tokens = _all_helper_tokens()
    return (
        "Variable: HELPER_TOKENS\n\n"
        f"Current Value ({len(tokens)}):\n{_helper_numbered(tokens)}\n\n"
        "Tokens marked (env) come from the HELPER_TOKENS environment variable."
    )


_HELPER_ADD_HINT = (
    "Variable: HELPER_TOKENS\n\n"
    "Send one or more bot tokens, separated by a space or a new line.\n\n"
    "Example: `123456789:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx 987654321:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`\n\n"
    "Your message is deleted as soon as it is read. Make sure every bot is an admin of LEECH_DUMP_CHAT."
)


def _helper_remove_hint() -> str:
    return (
        "Variable: HELPER_TOKENS\n\n"
        f"Current Value:\n{_helper_numbered(_all_helper_tokens())}\n\n"
        "Send the number(s) of the token(s) to remove, separated by a space (example: `2 4`), "
        "or send the full token."
    )


_HELPER_DUMP_HINT = (
    "Variable: LEECH_DUMP_CHAT\n\n"
    "Description: Chat where the helper bots work. Every helper bot must be an admin there.\n\n"
    "Send the numeric chat ID (e.g. -1001234567890) or @username. Send `none` to clear."
)


async def _input_helper(client: Client, message: Message, key: str, value: str) -> None:
    """Admin typed tokens (helper_add), numbers / a token to remove (helper_remove) or the dump chat (helper_dump).

    The typed message is deleted (it holds secrets) and the Set prompt is edited into the result."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    prompt  = _prompt.pop(user_id, None)
    _pending.pop(user_id, None)

    with suppress(Exception):
        await message.delete()                          # the tokens the admin typed must not stay in the chat

    if key == "helper_add":
        found = _split_tokens(value)
        valid = [t for t in found if _HELPER_TOKEN_RE.match(t) and t != config.BOT_TOKEN]
        main_token = sum(1 for t in found if t == config.BOT_TOKEN)
        invalid = len(found) - len(valid) - main_token
        added, dup = store.add_helper_tokens(list(dict.fromkeys(valid)))
        notes = [f"✅ Added {added} token(s)."]
        if dup:
            notes.append(f"{dup} already saved.")
        if invalid:
            notes.append(f"⚠️ {invalid} invalid (a token looks like 123456789:AAF...).")
        if main_token:
            notes.append("⚠️ The main bot's own token can't be a helper token.")
        result = " ".join(notes)

    elif key == "helper_remove":
        tokens = _all_helper_tokens()
        env = set(store.get_env_helper_tokens())
        picked: set[str] = set()
        for part in _split_tokens(value):
            if part.isdigit() and 1 <= int(part) <= len(tokens):
                picked.add(tokens[int(part) - 1])
            elif part in tokens:
                picked.add(part)
        from_env = picked & env
        removed = store.remove_helper_tokens(picked - env)
        notes = [f"✅ Removed {removed} token(s)." if removed else "⚠️ No saved token matched."]
        if from_env:
            notes.append(f"{len(from_env)} come from the HELPER_TOKENS environment variable - remove them there.")
        result = " ".join(notes)

    else:  # helper_dump
        if value.lower() in ("none", "off", "disable", "disabled", "0", ""):
            store.set("leech_dump_chat", None)
            result = "✅ LEECH_DUMP_CHAT cleared."
        else:
            store.set("leech_dump_chat", int_or_str(value))
            result = "✅ LEECH_DUMP_CHAT updated."

    await _show_in_prompt(client, chat_id, prompt, result + "\n\n" + _helper_text(), _helper_keyboard())


async def _check_helper_token(http: aiohttp.ClientSession, token: str, chat) -> tuple[bool, str]:
    """Is the token a working bot, and is that bot an admin of the dump chat?"""
    base = f"https://api.telegram.org/bot{token}"
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with http.post(f"{base}/getMe", timeout=timeout) as resp:
            me = await resp.json()
        if not me.get("ok"):
            return False, "invalid token"
        bot = me["result"]
        async with http.post(f"{base}/getChatMember", timeout=timeout,
                             json={"chat_id": chat, "user_id": bot["id"]}) as resp:
            member = await resp.json()
    except Exception as e:
        return False, type(e).__name__
    if not member.get("ok"):
        return False, (member.get("description") or "chat error").replace("Bad Request: ", "")[:70]
    status = member["result"].get("status")
    if status in ("administrator", "creator"):
        return True, f"@{bot.get('username', bot['id'])}"
    return False, f"not admin ({status})"


async def _helper_verify_text() -> str:
    tokens = _all_helper_tokens()
    chat = config.LEECH_DUMP_CHAT
    sem = asyncio.Semaphore(10)

    async with aiohttp.ClientSession() as http:
        async def one(token: str) -> tuple[bool, str]:
            async with sem:
                return await _check_helper_token(http, token, chat)
        results = await asyncio.gather(*(one(t) for t in tokens))

    rows = [(ok, i, _mask_token(t), info) for i, (t, (ok, info)) in enumerate(zip(tokens, results), 1)]
    ready = sum(1 for ok, *_ in rows if ok)
    rows.sort(key=lambda r: (r[0], r[1]))               # problems first
    lines = [f"{i}. {'✅' if ok else '❌'} {masked} - {info}"
             for ok, i, masked, info in rows[:_HELPER_SHOW_MAX]]
    if len(rows) > _HELPER_SHOW_MAX:
        lines.append(f"…and {len(rows) - _HELPER_SHOW_MAX} more")
    return (
        "Variable: HELPER_TOKENS\n\n"
        f"LEECH_DUMP_CHAT: {_dump_chat_value()}\n"
        f"Ready: {ready}/{len(tokens)}\n\n"
        + "\n".join(lines)
    )


# ── Force Sub screens ─────────────────────────────────────────────────────────

def _fsub_menu_text() -> str:
    return (
        "Variable: FORCE_SUB\n\n"
        "Description: Channel users must join before they can use the bot.\n\n"
        "Choose the channel you want to set for the above Var."
    )


def _fsub_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴄᴜꜱᴛᴏᴍ ᴍᴇꜱꜱᴀɢᴇ", "fsub:view:fsub_text")],
        [_btn("ᴄᴜꜱᴛᴏᴍ ʙᴜᴛᴛᴏɴ",  "fsub:view:fsub_button")],
        [_btn("ʙᴀᴄᴋ",           "bset:setch")],
    ])


# Variable name + description shown on the Custom Message / Custom Button screens
_FSUB_ITEM_INFO: dict[str, tuple[str, str]] = {
    # Both descriptions start with the same words as the FORCE_SUB screen ("Channel users must
    # join ...") so the first line wraps exactly like it does there and the bubble gets the
    # same width.
    "fsub_text": (
        "FORCE_SUB_TEXT",
        "Channel users must join the Force Sub channel to use the bot. Until they do, "
        "they see this message. When it is not set, the default message is used.",
    ),
    "fsub_button": (
        "FORCE_SUB_BUTTON",
        "Channel users must join the Force Sub channel to use the bot. This button is "
        "shown below the message they see, written as NAME | link (one per line).",
    ),
}


def _fsub_item_text(key: str) -> str:
    var, desc = _FSUB_ITEM_INFO[key]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_fmt(store.get(key))}\n\n"
        "Tap a button below to configure a setting."
    )


def _fsub_set_text(key: str) -> str:
    """Screen shown after SET on Custom Message / Custom Button: Variable, Description,
    Current Value, then what to send (same layout as the Log Channel set screen)."""
    label, hint = _FSUB_ITEMS[key]
    if key not in _FSUB_ITEM_INFO:
        return f"Set {label}\n\n{hint}"
    var, desc = _FSUB_ITEM_INFO[key]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_fmt(store.get(key))}\n\n"
        f"{hint}"
    )


def _fsub_staged_text(key: str, value: str, verified: bool) -> str:
    """Typed Custom Message / Custom Button waiting for the Verify / Update taps."""
    var, desc = _FSUB_ITEM_INFO[key]
    if not value:
        shown = "none (clear)"
    else:
        shown = value if len(value) <= 800 else value[:800] + "…"
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"New Value: {shown}\n\n"
        + ("Tap Update to save it." if verified else "Tap Verify to check it.")
    )


def _fsub_staged_keyboard(key: str, verified: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴜᴘᴅᴀᴛᴇ", f"fsub:update:{key}") if verified else _btn("ᴠᴇʀɪꜰʏ", f"fsub:verify:{key}")],
        [_btn("ʙᴀᴄᴋ",   f"fsub:view:{key}")],
    ])


def _fsub_problem(key: str, value: str) -> str | None:
    """The Verify check. Returns the problem text, or None when the value is fine."""
    if not value:
        return None
    if key == "fsub_button":
        buttons, bad = parse_buttons(value)
        if bad or not buttons:
            return "⚠️ Invalid button format. Use  NAME | link  (one per line)."
    elif key == "fsub_text" and len(value) > 3500:
        return "⚠️ The message is too long. Keep it under 3500 characters."
    return None


async def _show_in_prompt(client: Client, chat_id: int, prompt, text: str,
                          markup: InlineKeyboardMarkup) -> None:
    """Edit the Set prompt message in place (no new page). Sends a fresh one only if it is gone."""
    if prompt:
        try:
            await client.edit_message_text(
                prompt[0], prompt[1], text,
                reply_markup=markup, parse_mode=ParseMode.DISABLED,
            )
            return
        except MessageNotModified:
            return
        except Exception:
            pass
    await client.send_message(chat_id, text, reply_markup=markup, parse_mode=ParseMode.DISABLED)


def _fsub_item_keyboard(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",   f"fsub:set:{key}")],
        [_btn("ʀᴇꜱᴇᴛ", f"fsub:reset:{key}")],
        [_btn("ʙᴀᴄᴋ",  "fsub:menu")],
    ])


def _fsub_input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", "fsub:menu")]])


async def _fsub_edit(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup,
                     md: bool = False) -> None:
    """md=True renders the italic hint line; the custom message / button screens stay
    plain because they show the admin's own text."""
    try:
        await query.message.edit_text(
            text, reply_markup=markup,
            parse_mode=ParseMode.DEFAULT if md else ParseMode.DISABLED,
        )
    except MessageNotModified:
        pass


# ── Text input (admin types a new value) ──────────────────────────────────────

def _is_pending(_, __, message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in _pending)


async def _input_sudo(message: Message, value: str) -> None:
    if value.lower().startswith("remove "):
        try:
            target_id = int(value.split(None, 1)[1].strip())
            removed = store.remove_sudo_user(target_id)
            reply = (
                f"User `{target_id}` removed from sudo.\n\n"
                if removed else
                f"User `{target_id}` was not in the sudo list.\n\n"
            ) + _vars_text()
        except (ValueError, IndexError):
            reply = "Invalid format. Use `remove <user_id>`.\n\n" + _vars_text()
    else:
        try:
            target_id = int(value)
            store.add_sudo_user(target_id)
            reply = f"User `{target_id}` is now a sudo user.\n\n" + _vars_text()
        except ValueError:
            reply = "Invalid user ID. Send a numeric Telegram user ID.\n\n" + _vars_text()
    await message.reply_text(reply, reply_markup=_vars_keyboard(), quote=True)


# user_id -> (key, parsed value, verified): a typed Log / News channel value waiting for the Verify / Update taps
_staged: dict[int, tuple[str, object, bool]] = {}


def _parse_channel_value(key: str, value: str):
    """Typed text -> value to store (None = clear)."""
    if key == "log_channel":
        if value.lower() in ("none", "off", "disable", "disabled", "0", ""):
            return None
        try:
            return int(value)
        except ValueError:
            return value                     # keep as username string
    if value.lower() in ("none", "off", "disable", "disabled", ""):
        return None
    return value


def _confirm_text(key: str, value, verified: bool) -> str:
    v = _VARS[key]
    shown = "none (clear)" if value is None else f"`{value}`"
    closing = "Tap Update to save it." if verified else "Tap Verify to check it."
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"New Value: {shown}\n\n"
        + closing
    )


def _confirm_keyboard(key: str, verified: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴜᴘᴅᴀᴛᴇ", f"bset:update:{key}") if verified else _btn("ᴠᴇʀɪꜰʏ", f"bset:verify:{key}")],
        [_btn("ʙᴀᴄᴋ",   f"bset:view:{key}")],
    ])


async def _send_screen(client: Client, chat_id: int, reply_to: int | None,
                       text: str, markup: InlineKeyboardMarkup) -> None:
    """Send the screen as a new message, quoting the original /botsettings command
    (same look as the first screen). Falls back to a plain message."""
    if reply_to:
        try:
            orig = await client.get_messages(chat_id, reply_to)
            if orig and not getattr(orig, "empty", False):
                await orig.reply_text(text, reply_markup=markup, quote=True)
                return
        except Exception:
            pass
    await client.send_message(chat_id, text, reply_markup=markup)


async def _input_channel(client: Client, message: Message, key: str, value: str) -> None:
    """Log channel / News channel: the admin typed the value.

    The typed message is deleted and the Set prompt is edited (same message) into a
    Variable / Description / New Value screen. Tap Verify (top toast "Verified.", Log
    Channel only), then Update (saves, top toast "<Label> updated."). A top toast needs
    a button tap, so each step is its own button - see botsettings_callback.
    """
    user_id  = message.from_user.id
    chat_id  = message.chat.id
    prompt   = _prompt.pop(user_id, None)
    parsed   = _parse_channel_value(key, value)
    # only a Log Channel value needs the Verify step; a cleared value or the News Channel go straight to Update
    verified = not (key == "log_channel" and parsed)
    _staged[user_id] = (key, parsed, verified)

    with suppress(Exception):
        await message.delete()                      # the value the admin typed

    text, markup = _confirm_text(key, parsed, verified), _confirm_keyboard(key, verified)
    if prompt:
        try:
            await client.edit_message_text(prompt[0], prompt[1], text, reply_markup=markup)
            return
        except MessageNotModified:
            return
        except Exception:
            pass                                    # prompt is gone -> send a fresh screen
    await _send_screen(client, chat_id, prompt[2] if prompt else None, text, markup)


async def _input_fsub_item(client: Client, message: Message, key: str, value: str) -> None:
    """Custom Message / Custom Button: the admin typed the value.

    The typed message is deleted, the Set prompt turns (same message) into the
    Variable / Description / New Value screen, and Verify -> Update do the rest
    (see the fsub: callback; each tap shows a top toast)."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    prompt  = _prompt.get(user_id)

    with suppress(Exception):
        await message.delete()                          # the value the admin typed

    if value.lower() in ("none", "off", "disable", "disabled", ""):
        value = ""
    elif key == "fsub_text":
        # keep bold / italic / links the admin applied in Telegram
        value = message.text.markdown.strip() if message.entities else value
    else:  # fsub_button
        buttons, bad = parse_buttons(value)
        if bad or not buttons:
            await _show_in_prompt(
                client, chat_id, prompt,
                "⚠️ Invalid button format. Use  NAME | link  (one per line).\n\n" + _fsub_set_text(key),
                _fsub_input_keyboard(),
            )
            return                                      # stay in "waiting for value" mode
        value = "\n".join(f"{n} | {u}" for n, u in buttons)

    _pending.pop(user_id, None)
    _prompt.pop(user_id, None)
    verified = not value                                # clearing needs no check
    _staged[user_id] = (key, value, verified)
    await _show_in_prompt(
        client, chat_id, prompt,
        _fsub_staged_text(key, value, verified), _fsub_staged_keyboard(key, verified),
    )


async def _input_fsub(client: Client, message: Message, key: str, value: str) -> None:
    """Force Sub channel / Custom Message / Custom Button."""
    if key in _FSUB_ITEM_INFO:
        await _input_fsub_item(client, message, key, value)
        return
    user_id = message.from_user.id
    label = _FSUB_ITEMS[key][0]

    if value.lower() in ("none", "off", "disable", "disabled", ""):
        value = ""
    elif key == "force_sub":
        value = int_or_str(value)
    elif key == "fsub_text":
        # keep bold / italic / links the admin applied in Telegram
        value = message.text.markdown.strip() if message.entities else value
    else:  # fsub_button
        buttons, bad = parse_buttons(value)
        if bad or not buttons:
            await message.reply_text(
                "Invalid button format. Use  NAME | link  (one per line).\n\n"
                "Example:\nDISCUSS | https://t.me/shinchan_discuss",
                reply_markup=_fsub_input_keyboard(),
                quote=True,
                parse_mode=ParseMode.DISABLED,
            )
            return                      # stay in "waiting for value" mode
        value = "\n".join(f"{n} | {u}" for n, u in buttons)

    _pending.pop(user_id, None)
    store.set(key, value)

    # the bot has to be an admin of the channel, otherwise the join check can't run
    check = ""
    if key == "force_sub" and value:
        try:
            await client.get_chat(value)
        except Exception as e:
            check = (f"⚠️ Saved, but the bot could not open that channel: {type(e).__name__}.\n"
                     "Add the bot to the channel as an admin.\n\n")

    await message.reply_text(
        f"{label} updated.\n\n" + check + _fsub_menu_text(),
        reply_markup=_fsub_menu_keyboard(),
        quote=True,
    )


# ── Registration ──────────────────────────────────────────────────────────────

def can_use_in_maintenance(user_id: int) -> bool:
    """Admins (ADMIN_IDS), sudo users and premium users keep full access while MAINTENANCE_MODE is True;
    only normal (free) users are blocked. Premium = timed premium, expiry is checked on every call.
    Strict on purpose: with ADMIN_IDS unset nobody is exempt (see the guard in the True button)."""
    return is_staff(user_id) or store.is_timed_premium(user_id)


MAINTENANCE_TEXT = "This bot is under maintenance."

# While maintenance is on, a blocked user's message / command is deleted at once and the notice
# "This bot is under maintenance." is shown at the top of their chat. Telegram gives a bot only one way to
# put text in that top bar for a typed command: pin the message. So the notice is pinned silently, and
# after _NOTICE_SECONDS it is unpinned AND deleted again - nothing stays pinned. Another command inside
# that time keeps the same notice up a little longer.
# Set the environment variable MAINTENANCE_PIN=0 to skip the pin (the notice is then a plain chat message
# that is deleted after the same few seconds).
_NOTICE_SECONDS = 3.0
_PIN_NOTICE = os.environ.get("MAINTENANCE_PIN", "1").strip().lower() not in ("0", "false", "no", "off")
_maint_notices: dict[int, dict] = {}     # active: user_id -> {"id": notice message id (0 = still sending), "task": timer, "pinned": bool}

# Notice ids saved in settings ("maintenance_notices") while a notice is up. If the bot is restarted or
# crashes inside those few seconds, the leftover notice (also ones an older version pinned for good) is
# removed the next time that user writes to the bot.
_stored_notices: dict[int, int] = {}


def _load_stored_notices() -> None:
    try:
        for uid, val in (store.get("maintenance_notices") or {}).items():
            _stored_notices[int(uid)] = int(val[0] if isinstance(val, (list, tuple)) else val)
    except Exception as e:
        print(f"[WARN] could not load saved maintenance notices: {e}", flush=True)


def _persist_notices() -> None:
    with suppress(Exception):
        store.set("maintenance_notices", {str(u): [m, 0] for u, m in _stored_notices.items()})


async def _drop_stored_notice(client: Client, user_id: int) -> None:
    """Remove a notice that was left behind (restart / older version): unpin if needed, then delete."""
    msg_id = _stored_notices.pop(user_id, None)
    if msg_id:
        await _remove_notice(client, user_id, msg_id, pinned=True)
    _persist_notices()


def _maintenance_blocks(user_id: int) -> bool | None:
    """True = maintenance is on and this user is not allowed through, False = let them through,
    None = could not tell (storage error): treat as "let through"."""
    try:
        return store.get_maintenance() and not can_use_in_maintenance(user_id)
    except Exception as e:                           # never let a storage hiccup crash the gate
        print(f"[WARN] maintenance check failed: {e}", flush=True)
        return None


async def _remove_notice(client: Client, user_id: int, msg_id: int, pinned: bool = False) -> None:
    """Unpin (if it was pinned) and delete a maintenance notice. Retries once; failures are logged."""
    if pinned:
        with suppress(Exception):
            await client.unpin_chat_message(user_id, msg_id, both_sides=True)
    for attempt in (1, 2):
        try:
            await client.delete_messages(user_id, msg_id)
            return
        except Exception as e:
            if attempt == 2:
                print(f"[WARN] could not delete maintenance notice {msg_id} in chat {user_id}: {e}", flush=True)
            else:
                await asyncio.sleep(1.0)


async def _expire_notice(client: Client, user_id: int, entry: dict) -> None:
    try:
        await asyncio.sleep(_NOTICE_SECONDS)
    except asyncio.CancelledError:                   # a newer command restarted the timer
        return
    if _maint_notices.get(user_id) is entry:
        del _maint_notices[user_id]
    await _remove_notice(client, user_id, entry["id"], entry.get("pinned", False))
    if _stored_notices.pop(user_id, None) is not None:
        _persist_notices()


async def _show_notice(client: Client, user_id: int) -> None:
    """Show the maintenance notice at the top of the user's chat for a few seconds (one at a time)."""
    entry = _maint_notices.get(user_id)
    if entry:
        if entry["id"]:                              # already shown: keep it up a bit longer
            entry["task"].cancel()
            entry["task"] = asyncio.create_task(_expire_notice(client, user_id, entry))
        return                                       # (id 0 = being sent right now by another message)
    entry = {"id": 0, "task": None, "pinned": False}
    _maint_notices[user_id] = entry                  # claim first so parallel messages don't send twice
    try:
        sent = await client.send_message(user_id, MAINTENANCE_TEXT)
    except Exception:
        _maint_notices.pop(user_id, None)
        return
    entry["id"] = sent.id
    _stored_notices[user_id] = sent.id               # remembered until it is removed (survives a restart)
    _persist_notices()
    entry["task"] = asyncio.create_task(_expire_notice(client, user_id, entry))
    if not _PIN_NOTICE:
        return
    with suppress(Exception):
        # both_sides=True: pinned for the user too, so it appears in the bar at the top of the chat
        svc = await client.pin_chat_message(user_id, sent.id, disable_notification=True, both_sides=True)
        entry["pinned"] = True
        if hasattr(svc, "delete"):                   # remove the "bot pinned a message" service line
            with suppress(Exception):
                await svc.delete()


_notices_loaded = False


def _ensure_notices_loaded() -> None:
    global _notices_loaded
    if not _notices_loaded:
        _notices_loaded = True
        _load_stored_notices()



# ── Maintenance mode: runs before every other handler (group -3) ──────
# Everyone except admins / sudo / premium users gets one simple text and nothing else runs.

@Client.on_message(filters.private & filters.incoming, group=-3)
async def maintenance_message_gate(client: Client, message: Message) -> None:
    user = message.from_user
    if not user:
        return
    _ensure_notices_loaded()
    if user.id in _stored_notices and user.id not in _maint_notices:   # leftover from a restart / old version
        await _drop_stored_notice(client, user.id)
    if not _maintenance_blocks(user.id):         # False (let through) or None (unknown)
        return
    with suppress(Exception):                    # the command / message disappears from the chat
        await message.delete()
    await _show_notice(client, user.id)          # notice, gone again after a few seconds
    message.stop_propagation()                   # nothing else runs for this message

@Client.on_callback_query(group=-3)
async def maintenance_callback_gate(_: Client, query: CallbackQuery) -> None:
    if not _maintenance_blocks(query.from_user.id):     # False (let through) or None (unknown)
        return
    with suppress(Exception):
        await query.answer(MAINTENANCE_TEXT, show_alert=True)
    query.stop_propagation()

# ── /botsettings command ──────────────────────────────────────────────

@Client.on_message(filters.command(["botsettings", "botsetting", "bsetting", "bsettings"]) & filters.private)
async def botsettings_handler(client: Client, message: Message) -> None:
    if not await _require_message(client, message):
        return

    # command deleted, the /start (or whatever panel is open) message turns into the Bot Settings screen
    await panel.show(client, message, _settings_text(), _settings_keyboard())

# ── bset: buttons (main panel, Set Channel, Log/News/Sudo, Private Links) ──

@Client.on_callback_query(filters.regex(r"^bset:"))
async def botsettings_callback(client: Client, query: CallbackQuery) -> None:
    if not await _require_callback(query):
        return
    user_id = query.from_user.id

    parts  = query.data.split(":", 2)   # ["bset", action, key?]
    action = parts[1]
    key    = parts[2] if len(parts) > 2 else None

    _pending.pop(user_id, None)         # leaving a screen cancels a half-finished Set
    staged = _staged.pop(user_id, None)   # only the Confirm tap uses it, any other tap discards it
    if _awaiting_cookies.pop(user_id, None) is not None:    # leaving a cookies Set screen cancels the wait
        _save_awaiting_cookies()
    _ck_prompt.pop(user_id, None)

    # ── close ─────────────────────────────────────────────────────────
    if action == "close":
        await query.message.delete()
        await query.answer()
        return

    # ── back → main panel ──────────────────────────────────────────────
    if action == "back":
        await query.message.edit_text(
            _settings_text(),
            reply_markup=_settings_keyboard(),
        )
        await query.answer()
        return

    # ── Set Variables → Cookies / Sudo / Premium User ──────────────────────────
    if action == "setvar":
        await query.message.edit_text(_vars_text(), reply_markup=_vars_keyboard())
        await query.answer()
        return

    # ── Premium User → Set / Remove / Back ──────────────────────────────
    if action == "pview":
        await query.message.edit_text(_premium_text(), reply_markup=_premium_keyboard())
        await query.answer()
        return

    if action in ("pset", "prem"):
        _pending[user_id] = "premium_set" if action == "pset" else "premium_remove"
        title = "Set Premium User" if action == "pset" else "Remove Premium User"
        hint  = _PREMIUM_SET_HINT if action == "pset" else _PREMIUM_REMOVE_HINT
        await query.message.edit_text(
            f"{title}\n\n{hint}", reply_markup=_premium_input_keyboard(),
        )
        await query.answer()
        return

    # ── Pricing → plan list / plan screen / edit a field / enable / reorder / delete / reset ───
    if action in _PRICING_ACTIONS:
        await _pricing_action(query, action, key)
        return

    # ── Helper Token → Add / Remove / View / Verify / Leech Dump Chat / Reset / Back ───
    if action == "hview":
        await _edit_panel(query, _helper_text(), _helper_keyboard())
        await query.answer()
        return

    if action == "hlist":
        await _edit_panel(query, _helper_list_text(), _helper_back_keyboard())
        await query.answer()
        return

    if action in ("hadd", "hrem", "hdump"):
        if action == "hrem" and not store.get_saved_helper_tokens():
            await query.answer("No saved tokens to remove.", show_alert=True)
            return
        _pending[user_id] = {"hadd": "helper_add", "hrem": "helper_remove", "hdump": "helper_dump"}[action]
        _prompt[user_id] = (query.message.chat.id, query.message.id, None)
        text = {"hadd": _HELPER_ADD_HINT, "hrem": _helper_remove_hint(), "hdump": _HELPER_DUMP_HINT}[action]
        await _edit_panel(query, text, _helper_back_keyboard())
        await query.answer()
        return

    if action == "hverify":
        if not _all_helper_tokens():
            await query.answer("Add at least one helper token first.", show_alert=True)
            return
        if not config.LEECH_DUMP_CHAT:
            await query.answer("Set LEECH_DUMP_CHAT first (it is mandatory).", show_alert=True)
            return
        await query.answer("⏳ Verifying tokens...")
        result = await _helper_verify_text()
        with suppress(MessageNotModified):           # plain text: Telegram's error texts are shown as they are
            await query.message.edit_text(result, reply_markup=_helper_back_keyboard(),
                                          parse_mode=ParseMode.DISABLED)
        return

    if action == "hreset":
        store.clear_helper_tokens()                  # tokens from the HELPER_TOKENS environment variable stay
        await _edit_panel(query, "Helper tokens have been reset.\n\n" + _helper_text(), _helper_keyboard())
        await query.answer("Helper tokens reset.")
        return

    # ── Cookies → YouTube / Instagram / Facebook / Pinterest Cookies / Back ─────
    if action == "cookies":
        await _edit_panel(query, _cookies_text(), _cookies_keyboard())
        await query.answer()
        return

    # ── <Platform> Cookies → SET / RESET / BACK ─────────────────────────
    if action == "ckview" and key in _COOKIE_PLATFORMS:
        await _edit_panel(query, _cookie_detail_text(key), _cookie_detail_keyboard(key))
        await query.answer()
        return

    if action == "ckset" and key in _COOKIE_PLATFORMS:
        if user_id not in config.ADMIN_IDS:
            await query.answer(messages.NOT_ADMIN, show_alert=True)
            return
        _awaiting_cookies[user_id] = key
        _save_awaiting_cookies()
        _ck_prompt[user_id] = (query.message.chat.id, query.message.id)
        await _edit_panel(query, _cookie_set_text(key), _cookie_input_keyboard(key))
        await query.answer()
        return

    if action == "ckreset" and key in _COOKIE_PLATFORMS:
        await cookies_store.delete(key)
        await _edit_panel(query, _cookie_detail_text(key), _cookie_detail_keyboard(key))
        await query.answer(f"✅ {_COOKIE_PLATFORMS[key][0]} cookies reset.")
        return

    # ── Set Channel → Log Channel / Force Sub / News Channel ────────────
    if action == "setch":
        await query.message.edit_text(
            _SET_CHANNEL_TEXT,
            reply_markup=_set_channel_keyboard(),
        )
        await query.answer()
        return

    # ── True/False variables (Maintenance) ────────────────────────────────
    if action == "boolview" and key in _BOOL_VARS:
        await query.message.edit_text(
            _bool_detail_text(key),
            reply_markup=_bool_keyboard(key),
        )
        await query.answer()
        return

    if action == "setbool" and key:
        var_key, _, flag = key.partition(":")
        if var_key in _BOOL_VARS and flag in ("0", "1"):
            if var_key == "maintenance" and flag == "1" and not config.ADMIN_IDS:
                await query.answer(
                    "Set ADMIN_IDS (or add a Sudo user) first. Otherwise nobody could switch maintenance off again.",
                    show_alert=True,
                )
                return
            store.set(var_key, flag == "1")
            try:
                await query.message.edit_text(
                    _bool_detail_text(var_key),
                    reply_markup=_bool_keyboard(var_key),
                )
            except MessageNotModified:   # tapped the value that is already set
                pass
            if var_key == "maintenance":
                # short toast at the top of the chat (2-3 sec), admins only
                await query.answer("Bot is under maintenance." if flag == "1" else "Bot is active.")
            else:
                await query.answer(f"{_BOOL_VARS[var_key]['var']} set to {flag == '1'}")
            return

    # ── verify → step 1: check the bot can post in the channel, top toast ──
    if action == "verify" and key == "log_channel":
        if not staged or staged[0] != key:
            await query.answer("Nothing to verify. Send the value again.", show_alert=True)
            return
        value = staged[1]
        try:
            await _bot_api_send(value, "✅ Log channel connected.")
        except Exception as e:
            _staged[user_id] = (key, value, False)          # stay on Verify, can retry
            await query.answer(
                f"⚠️ Could not verify ({type(e).__name__}). Add the bot to the channel "
                "as an admin with Post Messages.",
                show_alert=True,
            )
            return
        _staged[user_id] = (key, value, True)
        await query.answer("✅ Verified.")                  # top toast
        try:
            await query.message.edit_text(
                _confirm_text(key, value, True), reply_markup=_confirm_keyboard(key, True),
            )
        except MessageNotModified:
            pass
        return

    # ── update → step 2: save the value, top toast ──────────────────────
    if action == "update" and key in ("log_channel", "news_channel"):
        if not staged or staged[0] != key or not staged[2]:
            await query.answer("Nothing to update. Send the value again.", show_alert=True)
            return
        store.set(key, staged[1])
        await query.answer(f"✅ {_LABELS[key]} updated.")  # top toast
        try:
            await query.message.edit_text(
                _detail_text(key), reply_markup=_detail_keyboard(key),
            )
        except MessageNotModified:
            pass
        return

    # ── view → show detail (SET / RESET / BACK) ────────────────────────
    if action == "view" and key in _LABELS:
        await query.message.edit_text(
            _detail_text(key),
            reply_markup=_detail_keyboard(key),
        )
        await query.answer()
        return

    # ── reset → clear value, return to main panel ──────────────────────
    if action == "reset" and key in _LABELS:
        if key == "sudo":
            store.clear_sudo_users()                 # clears the saved sudo list (env ADMIN_IDS stay)
        else:
            store.set(key, None)
        if key == "sudo":
            await query.message.edit_text(
                f"{_LABELS[key]} has been reset.\n\n" + _vars_text(),
                reply_markup=_vars_keyboard(),
            )
        else:
            await query.message.edit_text(
                f"{_LABELS[key]} has been reset.\n\n" + _settings_text(),
                reply_markup=_settings_keyboard(),
            )
        await query.answer(f"{_LABELS[key]} reset.")
        return

    # ── set → prompt admin to type new value ───────────────────────────
    if action == "set" and key in _LABELS:
        _pending[user_id] = key
        _prompt[user_id] = (query.message.chat.id, query.message.id,
                            getattr(query.message, "reply_to_message_id", None))
        await query.message.edit_text(
            _log_set_text() if key == "log_channel"
            else _news_set_text() if key == "news_channel"
            else f"Set {_LABELS[key]}\n\n{_HINTS[key]}",
            reply_markup=_input_keyboard(key),
        )
        await query.answer()
        return

    await query.answer()

# ── fsub: buttons (Force Sub, Custom Message, Custom Button) ───────────

@Client.on_callback_query(filters.regex(r"^fsub:"))
async def fsub_callback(_: Client, query: CallbackQuery) -> None:
    if not await _require_callback(query):
        return
    user_id = query.from_user.id

    _, action, *rest = query.data.split(":")
    key = rest[0] if rest else None
    _pending.pop(user_id, None)
    staged = _staged.pop(user_id, None)     # only Verify / Update use it, any other tap discards it

    # ── verify → step 1: check the typed value, top toast ──────────────
    if action == "verify" and key in _FSUB_ITEM_INFO:
        if not staged or staged[0] != key:
            await query.answer("Nothing to verify. Send the value again.", show_alert=True)
            return
        value = staged[1]
        problem = _fsub_problem(key, value)
        if problem:
            _staged[user_id] = (key, value, False)      # stay on Verify
            await query.answer(problem, show_alert=True)
            return
        _staged[user_id] = (key, value, True)
        await query.answer("✅ Verified.")              # top toast
        await _fsub_edit(query, _fsub_staged_text(key, value, True),
                         _fsub_staged_keyboard(key, True))
        return

    # ── update → step 2: save the value, top toast ─────────────────────
    if action == "update" and key in _FSUB_ITEM_INFO:
        if not staged or staged[0] != key or not staged[2]:
            await query.answer("Nothing to update. Send the value again.", show_alert=True)
            return
        store.set(key, staged[1])
        await query.answer(f"✅ {_FSUB_ITEMS[key][0]} updated.")   # top toast
        await _fsub_edit(query, _fsub_item_text(key), _fsub_item_keyboard(key))
        return

    if action == "menu":
        await _fsub_edit(query, _fsub_menu_text(), _fsub_menu_keyboard(), md=True)

    elif key in _FSUB_ITEMS:
        label, hint = _FSUB_ITEMS[key]
        if action == "view":
            await _fsub_edit(query, _fsub_item_text(key), _fsub_item_keyboard(key))
        elif action == "set":
            _pending[user_id] = key
            _prompt[user_id] = (query.message.chat.id, query.message.id, None)
            await _fsub_edit(query, _fsub_set_text(key), _fsub_input_keyboard())
        elif action == "reset":
            store.set(key, "")
            await _fsub_edit(query, f"{label} has been reset.\n\n" + _fsub_menu_text(),
                             _fsub_menu_keyboard(), md=True)

    await query.answer()

# ── Text input: the admin typed the new value ─────────────────────────
# group=-2 so it runs before the cookies paste handler below (-1) and the link handler (0); every path ends in stop_propagation()
# so the typed value is never treated as a link.

@Client.on_message(filters.private & filters.text & filters.create(_is_pending), group=-2)
async def pending_input(client: Client, message: Message) -> None:
    user_id = message.from_user.id
    key     = _pending.get(user_id)
    value   = message.text.strip()

    # A command (e.g. /botsettings) cancels the Set and runs normally
    if value.startswith("/"):
        _pending.pop(user_id, None)
        message.continue_propagation()

    if key in ("premium_set", "premium_remove"):
        await _input_premium(message, key, value)
    elif key in ("helper_add", "helper_remove", "helper_dump"):
        await _input_helper(client, message, key, value)
    elif key in ("plan_add", "plan_edit"):
        await _input_plan(client, message, key, value)
    elif key == "sudo":
        _pending.pop(user_id, None)
        await _input_sudo(message, value)
    elif key in _VARS:
        _pending.pop(user_id, None)
        await _input_channel(client, message, key, value)
    elif key in _FSUB_ITEMS:
        await _input_fsub(client, message, key, value)
    else:
        _pending.pop(user_id, None)

    message.stop_propagation()


# ═════════════════════════════════════════════════════════════════════════════
#  Cookies upload (opened from /botsettings → Set Variables → Cookies → <Platform> Cookies → SET)
# ═════════════════════════════════════════════════════════════════════════════

# admin user_id -> platform ("youtube" / "instagram" / "facebook" / "pinterest") whose cookies the
# next document or pasted base64 text will be saved for.
# Persisted to disk so an in-flight upload isn't silently lost if the bot process restarts
# between the SET tap and the cookies actually being sent.
_AWAITING_COOKIES_STATE_FILE = os.path.join(os.path.dirname(__file__), "..", ".awaiting_cookies.json")


def _load_awaiting_cookies() -> dict[int, str]:
    try:
        with open(_AWAITING_COOKIES_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if isinstance(data, list):                      # older format: a plain list of user ids (YouTube only)
        return {int(u): "youtube" for u in data}
    return {int(u): p for u, p in data.items() if p in config.COOKIE_FILES}


def _save_awaiting_cookies() -> None:
    try:
        with open(_AWAITING_COOKIES_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({str(u): p for u, p in _awaiting_cookies.items()}, f)
    except Exception as exc:
        log.warning("Failed to persist awaiting-cookies state: %s", exc)


_awaiting_cookies: dict[int, str] = _load_awaiting_cookies()


@Client.on_message(filters.command("cancel") & filters.private)
async def cancel_cookies_cmd(client: Client, message: Message):
    # Only admins can be waiting for a cookies upload; for everyone else /cancel just disappears.
    if message.from_user and message.from_user.id in _awaiting_cookies:
        _awaiting_cookies.pop(message.from_user.id, None)
        _ck_prompt.pop(message.from_user.id, None)
        _save_awaiting_cookies()
        await panel.notice(client, message, messages.COOKIES_UPLOAD_CANCELLED)
    else:
        await panel.drop_command(message)


def _looks_like_cookies(content: str) -> bool:
    return bool(
        content.strip()
        and ("\t" in content or "netscape" in content.lower() or content.strip().startswith("#"))
    )


def _save_cookies_content(content: str, platform: str = "youtube") -> None:
    dest = os.path.abspath(config.COOKIE_FILES[platform])
    tmp_path = dest + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, dest)


async def _cookies_saved(client: Client, message: Message, platform: str, content: str) -> None:
    """The cookies file is written: keep the backup copies and turn the Set screen back into the
    platform's Variable / Description / Current Value screen. The message the admin sent (the file or
    the pasted text) is deleted, so the cookies do not stay in the chat."""
    user_id = message.from_user.id
    _awaiting_cookies.pop(user_id, None)
    _save_awaiting_cookies()
    prompt = _ck_prompt.pop(user_id, None)

    log.info("%s cookies saved by admin %s -> %s", platform, user_id, os.path.abspath(config.COOKIE_FILES[platform]))
    durable = await cookies_store.save(content, platform)     # keep a copy that survives restarts

    with suppress(Exception):
        await message.delete()

    note = "" if durable else (
        "\n\nNote: MONGO_URI is not set, so these cookies are lost when the disk is reset."
    )
    await _show_in_prompt(
        client, message.chat.id, prompt,
        f"{_COOKIE_PLATFORMS[platform][0]} cookies saved.{note}\n\n" + _cookie_detail_text(platform),
        _cookie_detail_keyboard(platform),
    )


@Client.on_message(
    filters.text & filters.private & admin_filter & ~filters.command(["cancel"]),
    group=-1,
)
async def receive_cookies_text(client: Client, message: Message):
    # group=-1 so this runs *before* downloader.link_handler (group 0) — pyrogram
    # only invokes the first matching handler per group, so without a lower group
    # here, any pasted base64 text would be swallowed by the link handler before this one ran.
    platform = _awaiting_cookies.get(message.from_user.id)
    if not platform:
        return
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return

    # Strip whitespace/newlines a user might introduce when pasting on mobile.
    cleaned = "".join(text.split())
    try:
        decoded = base64.b64decode(cleaned, validate=True)
        content = decoded.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        await message.reply_text(messages.COOKIES_INVALID_BASE64, quote=True)
        raise StopPropagation

    if not _looks_like_cookies(content):
        await message.reply_text(messages.COOKIES_INVALID_BASE64, quote=True)
        raise StopPropagation

    _save_cookies_content(content, platform)
    await _cookies_saved(client, message, platform, content)
    raise StopPropagation


@Client.on_message(filters.document & filters.private & admin_filter)
async def receive_cookies(client: Client, message: Message):
    platform = _awaiting_cookies.get(message.from_user.id)
    if not platform:
        # Admin sent a document without tapping SET first — don't silently swallow it,
        # tell them what to do instead.
        await message.reply_text(
            "I'm not expecting a file right now. Open /botsettings -> Set Variables "
            "-> Cookies, pick the platform and tap Set first, then send the cookies.txt file.",
            quote=True,
        )
        return

    document = message.document
    if document.file_size and document.file_size > 1 * 1024 * 1024:
        await message.reply_text(messages.COOKIES_UPLOAD_TOO_LARGE, quote=True)
        return

    file_name = (document.file_name or "").lower()
    if file_name and not file_name.endswith((".txt", ".cookies")):
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    dest = os.path.abspath(config.COOKIE_FILES[platform])
    tmp_path = dest + ".tmp"
    try:
        await client.download_media(message, file_name=tmp_path)
    except Exception as exc:
        log.warning("Failed to download cookies document: %s", exc)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    if not os.path.exists(tmp_path):
        log.warning("download_media reported success but tmp cookies file is missing: %s", tmp_path)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    try:
        with open(tmp_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except Exception:
        os.remove(tmp_path)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    if not _looks_like_cookies(content):
        os.remove(tmp_path)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    os.replace(tmp_path, dest)
    await _cookies_saved(client, message, platform, content)
