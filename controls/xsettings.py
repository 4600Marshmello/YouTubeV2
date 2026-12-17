"""
plugins/xsettings.py — every command and handler that is not /botsettings or /usersettings.

  /start, /help, /privacy      start screen (+ the Usersetting button and its Back), help, privacy,
                               the Force Sub "check" button
  /plans                       button with the user's signed link to the pricing website (webapps/);
                               the Approve / Reject buttons of new orders are answered here too
  /stats, /broadcast           admin commands (ADMIN_IDS only)
  any other /command           removed from the chat

/botsettings (with the maintenance gate and the cookies upload) is in plugins/bsetting.py,
/usersettings is in plugins/usetting.py.
"""

import asyncio
import html
import logging
import os
import time
from contextlib import suppress

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services import database as store
from services import telegram as messages
from services import telegram as panel
from services import variables as config
from services.database import db, is_staff
from services.telegram import enforce, is_subscribed
from webapps import links as web_links
from webapps import plans as plan_lib
from controls.bsetting import admin_filter
from controls.usetting import _usersetting_keyboard, _usersetting_text

log = logging.getLogger("bot")


# ═════════════════════════════════════════════════════════════════════════════
#  /start, /help, /privacy
# ═════════════════════════════════════════════════════════════════════════════

def _start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(messages.BTN_USERSETTING, callback_data="start:usersetting")]]
    )


def _start_text(client: Client) -> str:
    bot_name = client.me.first_name if client.me else config.BOT_NAME
    return messages.START_TEXT.format(bot_name=bot_name, news_channel=config.NEWS_CHANNEL_URL)


@Client.on_message(filters.command("start") & filters.private)
async def start_cmd(client: Client, message: Message):
    user = message.from_user
    if not await enforce(client, message):
        return
    await db.add_user(user.id, user.first_name or "there", user.username)
    # First /start: the start message is sent (replying to /start, which stays). /start again later:
    # the command is deleted and the existing panel is switched back to the start screen.
    await panel.show(client, message, _start_text(client), _start_keyboard(), anchor=True)


@Client.on_callback_query(filters.regex(r"^forcesub:check$"))
async def forcesub_check_cb(client: Client, query: CallbackQuery):
    if not query.from_user or not await is_subscribed(client, query.from_user.id):
        await query.answer(messages.FORCE_SUB_STILL_NOT_JOINED, show_alert=True)
        return
    await query.answer()
    try:
        await query.message.delete()
    except Exception:
        pass
    user = query.from_user
    await db.add_user(user.id, user.first_name or "there", user.username)
    sent = await client.send_message(
        query.message.chat.id,
        _start_text(client),
        reply_markup=_start_keyboard(),
    )
    panel.remember(sent)


@Client.on_callback_query(filters.regex(r"^start:usersetting$"))
async def start_usersetting_cb(client: Client, query: CallbackQuery):
    # Opens the User Settings panel by editing the /start message in place
    # (same way the /botsettings panels move between screens).
    with suppress(MessageNotModified):
        await query.message.edit_text(
            _usersetting_text(),
            reply_markup=_usersetting_keyboard(),
        )
    await query.answer()


@Client.on_callback_query(filters.regex(r"^start:home$"))
async def start_home_cb(client: Client, query: CallbackQuery):
    # "Back" on the User Settings panel -> back to the /start message.
    with suppress(MessageNotModified):
        await query.message.edit_text(
            _start_text(client),
            reply_markup=_start_keyboard(),
        )
    await query.answer()


@Client.on_message(filters.command("help") & filters.private)
async def help_cmd(client: Client, message: Message):
    await panel.show(client, message, messages.HELP_TEXT, panel.back_keyboard())


@Client.on_message(filters.command("privacy") & filters.private)
async def privacy_cmd(client: Client, message: Message):
    await panel.show(client, message, messages.PRIVACY_TEXT, panel.back_keyboard())


# ═════════════════════════════════════════════════════════════════════════════
#  /plans and the order buttons (pricing website, see webapps/)
# ═════════════════════════════════════════════════════════════════════════════

@Client.on_message(filters.command("plans") & filters.private)
async def plans_cmd(client: Client, message: Message):
    # No Force Sub check here on purpose: premium users skip it, so a user who is blocked by it must
    # still be able to open the page and buy a plan.
    user = message.from_user
    if not user:
        return
    if not (config.WEB_SECRET and config.WEB_BASE_URL.lower().startswith(("https://", "http://"))):
        await panel.show(client, message, messages.PLANS_OFF, panel.back_keyboard())
        return

    url = web_links.build_url(
        config.WEB_BASE_URL, config.WEB_SECRET, user.id, ttl=config.WEB_LINK_TTL_HOURS * 3600
    )
    end = store.get_timed_premium().get(user.id)
    status = (
        messages.PLANS_STATUS_ACTIVE.format(left=plan_lib.format_left(end - time.time()))
        if end else messages.PLANS_STATUS_NONE
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(messages.BTN_PLANS, url=url)],
        [InlineKeyboardButton(messages.BTN_BACK, callback_data="start:home")],
    ])
    await panel.show(
        client, message,
        messages.PLANS_TEXT.format(hours=config.WEB_LINK_TTL_HOURS, status=status),
        markup,
    )


@Client.on_callback_query(filters.regex(r"^ord:(ok|no):(ORD-[A-F0-9]{10})$"))
async def order_decision_cb(client: Client, query: CallbackQuery):
    """Approve / Reject under a new-order message that the website sent to the admins."""
    admin = query.from_user
    if not admin or not is_staff(admin.id):
        await query.answer(messages.NOT_ADMIN, show_alert=True)
        return
    if not db.enabled:
        await query.answer("MongoDB is not configured, so orders cannot be handled.", show_alert=True)
        return

    verdict, order_id = query.matches[0].group(1), query.matches[0].group(2)
    new_status = "paid" if verdict == "ok" else "rejected"
    name = html.escape(admin.first_name or str(admin.id))

    try:
        order = await db.decide_order(order_id, new_status, admin.id)     # pending -> paid / rejected, atomically
    except Exception as exc:
        log.warning("Order %s: could not be updated (%s)", order_id, type(exc).__name__)
        await query.answer("Database error. Please try again.", show_alert=True)
        return

    if order is None:                                    # already handled by another admin (or unknown)
        current = None
        with suppress(Exception):
            current = await db.get_order(order_id)
        if not current:
            await query.answer("This order no longer exists.", show_alert=True)
            return
        await query.answer(messages.ORDER_ALREADY.format(status=current.get("status")), show_alert=True)
        with suppress(Exception):
            await query.message.edit_text(
                plan_lib.order_summary_html(current, f"Status: {html.escape(str(current.get('status')))}"),
                parse_mode=ParseMode.HTML,
            )
        return

    if new_status == "paid":
        try:
            seconds = int(order.get("duration_seconds") or 0)
            if seconds <= 0:
                raise ValueError("no duration")
            end = store.extend_timed_premium(int(order["user_id"]), seconds)    # adds to the time left
        except Exception as exc:
            log.error("Order %s: the plan could not be granted (%s)", order_id, type(exc).__name__)
            with suppress(Exception):
                await db.reopen_order(order_id, "paid")
            await query.answer("The plan could not be granted. The order is pending again.", show_alert=True)
            return
        left = plan_lib.format_left(end - time.time())
        status_line = messages.ORDER_APPROVED_ADMIN.format(admin=name, left=left)
        user_text = messages.ORDER_APPROVED_USER.format(plan=order["plan_name"], left=left)
        toast = "✅ Approved."
    else:
        status_line = messages.ORDER_REJECTED_ADMIN.format(admin=name)
        user_text = messages.ORDER_REJECTED_USER.format(order=order_id, plan=order["plan_name"])
        toast = "❌ Rejected."

    log.info("Order %s %s by %s", order_id, new_status, admin.id)
    with suppress(MessageNotModified):
        await query.message.edit_text(
            plan_lib.order_summary_html(order, status_line), parse_mode=ParseMode.HTML, reply_markup=None
        )
    await query.answer(toast)
    with suppress(Exception):                            # the buyer may have blocked the bot
        await client.send_message(int(order["user_id"]), user_text, parse_mode=ParseMode.DISABLED)


# ═════════════════════════════════════════════════════════════════════════════
#  /stats, /broadcast (admins)
# ═════════════════════════════════════════════════════════════════════════════

@Client.on_message(filters.command("stats") & filters.private & admin_filter)
async def stats_cmd(client: Client, message: Message):
    users = await db.user_count()
    downloads = await db.download_count()
    from handlers.youtube import ACTIVE as _running      # users with a download running right now
    queue = len(_running)
    cookies_status = (
        messages.COOKIES_OK if os.path.exists(config.COOKIES_FILE) else messages.COOKIES_MISSING
    )
    await panel.show(
        client,
        message,
        messages.STATS_TEXT.format(
            users=users, downloads=downloads, queue=queue, cookies_status=cookies_status
        ),
        panel.back_keyboard(),
    )


@Client.on_message(filters.command("stats") & filters.private & ~admin_filter)
async def stats_denied(client: Client, message: Message):
    await panel.show(client, message, messages.NOT_ADMIN, panel.back_keyboard())


@Client.on_message(filters.command("broadcast") & filters.private & admin_filter)
async def broadcast_cmd(client: Client, message: Message):
    if not message.reply_to_message:
        await panel.show(client, message, messages.BROADCAST_USAGE, panel.back_keyboard())
        return

    user_ids = await db.all_user_ids()
    replied = message.reply_to_message          # keep it: the command message is deleted by panel.show
    status = await panel.show(client, message, messages.BROADCAST_STARTED.format(count=len(user_ids)))

    sent, failed = 0, 0
    for uid in user_ids:
        try:
            await replied.copy(uid)
            sent += 1
        except RPCError:
            failed += 1
        await asyncio.sleep(0.05)  # gentle flood-wait avoidance

    await status.edit_text(
        messages.BROADCAST_DONE.format(sent=sent, failed=failed), reply_markup=panel.back_keyboard()
    )


@Client.on_message(filters.command("broadcast") & filters.private & ~admin_filter)
async def broadcast_denied(client: Client, message: Message):
    await panel.show(client, message, messages.NOT_ADMIN, panel.back_keyboard())


# ═════════════════════════════════════════════════════════════════════════════
#  unknown /commands
# ═════════════════════════════════════════════════════════════════════════════

# Any other /command (typo, old command, ...) has no screen: it is just removed from the chat.
# Commands handled elsewhere are excluded; /cancel and /cancel_<id> clean up after themselves.
_HANDLED_COMMANDS = [
    "start", "help", "privacy", "plans", "usersetting", "usersettings",
    "botsettings", "botsetting", "bsetting", "bsettings", "stats", "broadcast",
]


@Client.on_message(
    filters.private
    & filters.incoming
    & filters.text
    & filters.regex(r"^/")
    & ~filters.command(_HANDLED_COMMANDS)
    & ~filters.regex(r"^/cancel_[A-Za-z0-9]+")
    & ~filters.command("cancel"),
    group=10,
)
async def unknown_command_cleanup(client: Client, message: Message):
    await panel.drop_command(message)
