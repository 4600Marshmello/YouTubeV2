"""
webapps/notify.py - tells the admins about a new order, through the Bot API.

The message carries the Approve / Reject buttons. They are answered by the bot
(controls/xsettings.py, callback data "ord:ok:<order id>" / "ord:no:<order id>"), because Telegram
delivers a button press to the bot that owns the message - it does not matter that the website sent it.
"""

from __future__ import annotations

import asyncio
import logging

import aiohttp

from webapps import plans as plan_lib

log = logging.getLogger("web")


async def notify_admins(bot_token: str, admin_ids: list[int], order: dict) -> int:
    """Send the order to every admin. Returns how many deliveries worked. Never raises."""
    if not bot_token or not admin_ids:
        log.warning("Order %s: no BOT_TOKEN or no admins - nobody was notified.", order.get("order_id"))
        return 0

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    order_id = order["order_id"]
    text = plan_lib.order_summary_html(order, "⏳ Status: pending")
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"ord:ok:{order_id}"},
        {"text": "❌ Reject", "callback_data": f"ord:no:{order_id}"},
    ]]}

    async def send(http: aiohttp.ClientSession, chat_id: int) -> bool:
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True, "reply_markup": keyboard}
        try:
            async with http.post(url, json=payload) as resp:
                data = await resp.json(content_type=None)
            if data.get("ok"):
                return True
            log.warning("Order %s: admin %s not notified (%s)", order_id, chat_id, data.get("description"))
        except Exception as exc:                       # the message of a network error must not leak the token URL
            log.warning("Order %s: admin %s not notified (%s)", order_id, chat_id, type(exc).__name__)
        return False

    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        results = await asyncio.gather(*(send(http, int(a)) for a in admin_ids))
    return sum(1 for r in results if r)
