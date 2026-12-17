"""
webapps/plans.py - the plan model, shared by the bot (/botsettings -> Pricing, /plans, order approval)
and the website (pricing page). Standard library only.

Plans are saved in the bot's settings document (MongoDB `settings` / `bot_settings`, key "plans"):

    {"id": "pro", "name": "Pro", "price": 299, "currency": "INR", "duration": "30d",
     "features": ["..."], "badge": "Popular", "enabled": true, "order": 2, "example": false}

Only the bot writes them. The website reads them (webapps/store.py) and never writes.
"""

from __future__ import annotations

import html
import re
import time
from typing import Any

SETTINGS_KEY = "plans"
MAX_PLANS = 12
MAX_FEATURES = 10
MAX_NAME = 30
MAX_BADGE = 20
MAX_FEATURE_LEN = 80
MAX_PRICE = 1_000_000
DEFAULT_CURRENCY = "INR"

# Same duration format as /botsettings -> Premium User: 30m, 12h, 7d, 2w, 1mo, 1y.
_UNIT_SECONDS = {
    "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400,
    "mo": 30 * 86400, "y": 365 * 86400,
}
MAX_DURATION_SECONDS = 20 * 365 * 86400

_CURRENCY_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


# ── duration ─────────────────────────────────────────────────────────────────

def parse_duration(raw: Any) -> int | None:
    """'7d' -> 604800 seconds. None when invalid (same rules as the Premium User screen)."""
    m = re.fullmatch(r"(\d+)\s*(s|m|h|d|w|mo|y)", str(raw or "").strip().lower())
    if not m:
        return None
    seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    return seconds if 0 < seconds <= MAX_DURATION_SECONDS else None


def format_duration(seconds: int) -> str:
    """604800 -> '1 week', 2592000 -> '1 month', 5400 -> '90 minutes'."""
    seconds = int(seconds)
    for unit, name in (("y", "year"), ("mo", "month"), ("w", "week"), ("d", "day"),
                       ("h", "hour"), ("m", "minute"), ("s", "second")):
        size = _UNIT_SECONDS[unit]
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {name}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"


def format_left(seconds: float) -> str:
    """Time remaining as '6d 23h', '5h 10m' or '12m' (same look as the Premium User screen)."""
    secs = max(0, int(seconds) + 59)            # round up to the next minute (30 days reads "30d 0h")
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{max(m, 1)}m"


# ── price ────────────────────────────────────────────────────────────────────

def clean_price(value: Any) -> float | None:
    """Positive number with at most 2 decimals, or None."""
    text = str(value).strip().replace(",", "")
    if not re.fullmatch(r"\d{1,7}(\.\d{1,2})?", text):
        return None
    number = round(float(text), 2)
    return number if 0 < number <= MAX_PRICE else None


def clean_currency(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    return text if re.fullmatch(r"[A-Z]{3}", text) else None


def format_price(price: Any, currency: str = DEFAULT_CURRENCY) -> str:
    number = float(price)
    body = f"{number:,.0f}" if number == int(number) else f"{number:,.2f}"
    symbol = _CURRENCY_SYMBOLS.get(currency)
    return f"{symbol}{body}" if symbol else f"{currency} {body}"


def price_value(price: Any):
    """Whole prices are stored as int, others as float (cleaner in MongoDB and JSON)."""
    number = float(price)
    return int(number) if number == int(number) else number


# ── text fields ──────────────────────────────────────────────────────────────

def clean_text(value: Any, limit: int) -> str:
    text = _CTRL_RE.sub("", str(value or ""))
    return " ".join(text.split())[:limit]


def parse_features(raw: Any) -> tuple[list[str] | None, str | None]:
    """One feature per line (a leading - * • is ignored). 'none' clears the list."""
    text = str(raw or "").strip()
    if text.lower() in ("none", "off", "clear", ""):
        return [], None
    lines = []
    for line in text.splitlines():
        line = clean_text(line.lstrip("-*•· \t"), 10_000)
        if line:
            lines.append(line)
    if len(lines) > MAX_FEATURES:
        return None, f"Too many lines. Use at most {MAX_FEATURES} features."
    if any(len(line) > MAX_FEATURE_LEN for line in lines):
        return None, f"One feature is too long. Keep every line under {MAX_FEATURE_LEN} characters."
    return lines, None


def slugify(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20] or "plan"
    slug, n = base, 2
    while slug in taken:
        slug = f"{base}-{n}"
        n += 1
    return slug


# ── plan objects ─────────────────────────────────────────────────────────────

def normalize_plan(raw: Any, position: int = 0) -> dict | None:
    """One stored plan -> clean plan, or None when it is unusable. Tolerant on purpose: the website
    must keep working whatever happens to be stored."""
    if not isinstance(raw, dict):
        return None
    pid = str(raw.get("id") or "")
    name = clean_text(raw.get("name"), MAX_NAME)
    price = clean_price(raw.get("price"))
    duration = str(raw.get("duration") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9-]{1,24}", pid) or not name or price is None or parse_duration(duration) is None:
        return None
    features = raw.get("features")
    features = [clean_text(f, MAX_FEATURE_LEN) for f in features] if isinstance(features, list) else []
    try:
        order = int(raw.get("order", position))
    except (TypeError, ValueError):
        order = position
    return {
        "id": pid,
        "name": name,
        "price": price_value(price),
        "currency": clean_currency(raw.get("currency")) or DEFAULT_CURRENCY,
        "duration": duration,
        "features": [f for f in features if f][:MAX_FEATURES],
        "badge": clean_text(raw.get("badge"), MAX_BADGE),
        "enabled": bool(raw.get("enabled", True)),
        "order": order,
        "example": bool(raw.get("example", False)),
    }


def normalize_plans(raw_list: Any) -> list[dict]:
    """Stored list -> valid plans, unique ids, sorted by their order, at most MAX_PLANS."""
    plans, seen = [], set()
    for position, raw in enumerate(raw_list if isinstance(raw_list, list) else []):
        plan = normalize_plan(raw, position)
        if plan and plan["id"] not in seen:
            seen.add(plan["id"])
            plans.append(plan)
    plans.sort(key=lambda p: (p["order"], p["name"].lower()))
    return plans[:MAX_PLANS]


def renumber(plans: list[dict]) -> list[dict]:
    for index, plan in enumerate(plans, start=1):
        plan["order"] = index
    return plans


def default_plans() -> list[dict]:
    """Three example plans, clearly marked: the admin is expected to change them."""
    note = "Example plan - change it in /botsettings"
    return renumber([
        {"id": "basic", "name": "Basic", "price": 99, "currency": DEFAULT_CURRENCY, "duration": "7d",
         "features": ["Skips the Force Sub check", "Works during maintenance", "Example feature - edit me", note],
         "badge": "", "enabled": True, "example": True},
        {"id": "pro", "name": "Pro", "price": 299, "currency": DEFAULT_CURRENCY, "duration": "30d",
         "features": ["Everything in Basic", "Best value for regular use", "Example feature - edit me", note],
         "badge": "Popular", "enabled": True, "example": True},
        {"id": "ultra", "name": "Ultra", "price": 799, "currency": DEFAULT_CURRENCY, "duration": "90d",
         "features": ["Everything in Pro", "Longest access, lowest price per day", "Example feature - edit me", note],
         "badge": "", "enabled": True, "example": True},
    ])


def validate_field(field: str, raw: str) -> tuple[Any, str | None]:
    """Typed admin input for one field -> (value, None) or (None, error text)."""
    raw = str(raw or "").strip()
    if field == "name":
        value = clean_text(raw, 200)
        if not value or len(value) > MAX_NAME:
            return None, f"The name must be 1-{MAX_NAME} characters."
        return value, None
    if field == "price":
        value = clean_price(raw)
        return (price_value(value), None) if value is not None else (None, "Send a number above 0, like 299 or 149.50.")
    if field == "currency":
        value = clean_currency(raw)
        return (value, None) if value else (None, "Send a 3-letter currency code, like INR, USD or EUR.")
    if field == "duration":
        if parse_duration(raw) is None:
            return None, "Send the time like 30d. Units: m = minutes, h = hours, d = days, w = weeks, mo = months, y = years."
        return raw.lower().replace(" ", ""), None
    if field == "badge":
        if raw.lower() in ("none", "off", "clear", ""):
            return "", None
        value = clean_text(raw, 200)
        return (value, None) if len(value) <= MAX_BADGE else (None, f"The badge must be at most {MAX_BADGE} characters.")
    if field == "features":
        return parse_features(raw)
    return None, "Unknown field."


def parse_new_plan(raw: str, existing: list[dict]) -> tuple[dict | None, str | None]:
    """'Name | Price | Duration | Currency(optional)' -> a new enabled plan, or (None, error)."""
    if len(existing) >= MAX_PLANS:
        return None, f"You can have at most {MAX_PLANS} plans. Delete one first."
    parts = [p.strip() for p in str(raw or "").split("|")]
    if len(parts) not in (3, 4):
        return None, "Use the format  Name | Price | Duration  (currency is optional as a 4th part)."
    name, err = validate_field("name", parts[0])
    if err:
        return None, err
    price, err = validate_field("price", parts[1])
    if err:
        return None, err
    duration, err = validate_field("duration", parts[2])
    if err:
        return None, err
    currency = DEFAULT_CURRENCY
    if len(parts) == 4 and parts[3]:
        currency, err = validate_field("currency", parts[3])
        if err:
            return None, err
    plan = {
        "id": slugify(name, {p["id"] for p in existing}),
        "name": name, "price": price, "currency": currency, "duration": duration,
        "features": [], "badge": "", "enabled": True, "order": len(existing) + 1, "example": False,
    }
    return plan, None


# ── orders (shared by the website that creates them and the bot that approves them) ──

ORDER_STATUSES = ("pending", "paid", "rejected")


def order_summary_html(order: dict, status_line: str = "") -> str:
    """Telegram HTML text of an order (admin notification and its updated version)."""
    uid = int(order.get("user_id", 0))
    placed = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(order.get("created_at") or 0)))
    text = (
        f"🧾 <b>Order {html.escape(str(order.get('order_id', '')))}</b>\n\n"
        f'👤 User: <a href="tg://user?id={uid}">{uid}</a>\n'
        f"📦 Plan: <b>{html.escape(str(order.get('plan_name', '')))}</b> "
        f"({html.escape(format_duration(int(order.get('duration_seconds') or 0)))})\n"
        f"💰 Price: {html.escape(format_price(order.get('price', 0), str(order.get('currency') or DEFAULT_CURRENCY)))}\n"
        f"🕒 Placed: {placed}"
    )
    if status_line:
        text += "\n\n" + status_line
    return text
