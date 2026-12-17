"""
webapps/routes.py - the pages of the pricing site.

  GET  /pricing         public plans; with a valid signed link also "my plan" and buying
  POST /pricing/order   create a pending order (signed link + CSRF checked again here)
  GET  /healthz, /robots.txt, /

Nothing is trusted from the browser except what the link signature covers: the user id comes from
a verified link, the plan's price and duration come from the bot's settings, never from the form.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from webapps import links
from webapps import plans as plan_lib
from webapps.notify import notify_admins
from webapps.payments import get_provider
from webapps.security import (
    CSRF_COOKIE,
    csrf_ok,
    csrf_token,
    new_csrf_cookie,
    origin_ok,
    valid_csrf_cookie,
)
from webapps.store import StoreError

log = logging.getLogger("web")

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
router = APIRouter()

MAX_PENDING_ORDERS = 3
ORDER_ID_RE = re.compile(r"ORD-[A-F0-9]{10}")
PLAN_ID_RE = re.compile(r"[a-z0-9-]{1,24}")

# Messages are chosen by a short code in the URL (?msg=ok), never by text coming from the URL.
FLASH = {
    "ok":    ("success", "Order received! An admin will review it and activate your plan. You will get a message in Telegram."),
    "exists": ("info", "You already have a pending order for this plan. You will get a message in Telegram when it is reviewed."),
    "link":  ("error", "This link is invalid or has expired. Send /plans in the bot to get a new one."),
    "csrf":  ("error", "The security check failed. Reload the page and try again (cookies must be enabled)."),
    "rate":  ("error", "Too many requests. Please wait a minute and try again."),
    "plan":  ("error", "That plan is not available any more."),
    "limit": ("error", f"You already have {MAX_PENDING_ORDERS} pending orders. Please wait until they are reviewed."),
    "busy":  ("error", "The service is busy right now. Please try again in a moment."),
}
STATUS_TEXT = {"pending": "Waiting for review", "paid": "Activated", "rejected": "Rejected"}

_background: set = set()          # keeps fire-and-forget tasks alive until they finish


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _plan_view(plan: dict) -> dict:
    seconds = plan_lib.parse_duration(plan["duration"]) or 0
    return {
        "id": plan["id"],
        "name": plan["name"],
        "price_text": plan_lib.format_price(plan["price"], plan["currency"]),
        "duration_text": plan_lib.format_duration(seconds),
        "features": plan["features"],
        "badge": plan["badge"],
        "featured": bool(plan["badge"]),
        "example": plan["example"],
    }


def _date(ts: float) -> str:
    return time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(float(ts)))


def message_page(request: Request, status: int, title: str, text: str) -> Response:
    return templates.TemplateResponse(
        request, "message.html",
        {"title": title, "text": text, "code": status, **_base_context(request, title)},
        status_code=status, headers={"Cache-Control": "no-store"},
    )


def _base_context(request: Request, title: str, description: str = "") -> dict:
    cfg = request.app.state.cfg
    return {
        "brand": cfg.brand,
        "title": title,
        "description": description or f"Premium plans for {cfg.brand}.",
        "canonical": f"{cfg.base_url}/pricing" if cfg.base_url else str(request.url.replace(query="")),
        "asset_v": request.app.state.asset_v,
        "robots": "noindex, nofollow",
    }


def _redirect(cfg, check_params: dict | None, msg: str, order_id: str = "") -> RedirectResponse:
    params = dict(check_params or {})
    params["msg"] = msg
    if order_id:
        params["order"] = order_id
    anchor = "#status" if check_params else ""
    return RedirectResponse(f"/pricing?{urlencode(params)}{anchor}", status_code=303)


async def _read_form(request: Request, limit: int = 4096) -> dict | None:
    if "application/x-www-form-urlencoded" not in request.headers.get("content-type", ""):
        return None
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    try:
        data = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
    except (UnicodeDecodeError, ValueError):
        return None
    return {key: values[0] for key, values in data.items()}


@router.get("/")
async def index() -> RedirectResponse:
    return RedirectResponse("/pricing", status_code=302)


@router.get("/healthz")
async def healthz() -> PlainTextResponse:
    return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})


@router.get("/robots.txt")
async def robots(request: Request) -> PlainTextResponse:
    cfg = request.app.state.cfg
    text = "User-agent: *\nAllow: /pricing$\nDisallow: /pricing/\n"
    if cfg.base_url:
        text += f"Sitemap: {cfg.base_url}/sitemap.xml\n"
    return PlainTextResponse(text)


@router.get("/sitemap.xml")
async def sitemap(request: Request) -> Response:
    cfg = request.app.state.cfg
    loc = f"{cfg.base_url}/pricing" if cfg.base_url else str(request.url.replace(path="/pricing", query=""))
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           f"<url><loc>{loc}</loc></url></urlset>")
    return Response(xml, media_type="application/xml")


@router.get("/pricing", response_class=HTMLResponse)
async def pricing(request: Request):
    state = request.app.state
    cfg = state.cfg
    if not state.read_limiter.allow(_ip(request)):
        return message_page(request, 429, "Too many requests", "Please wait a moment and reload the page.")

    query = request.query_params
    check = links.verify(cfg.secret, query.get("uid"), query.get("exp"), query.get("sig"))

    try:
        plans = [_plan_view(p) for p in await state.store.plans() if p["enabled"]]
    except StoreError:
        return message_page(request, 503, "Temporarily unavailable",
                            "The plans cannot be loaded right now. Please try again in a minute.")

    flash = FLASH.get(query.get("msg", ""))
    ctx = _base_context(
        request,
        f"Pricing - {cfg.brand}",
        f"Choose a premium plan for {cfg.brand}. Skip the join-channel check and keep using the bot during maintenance.",
    )
    ctx.update({
        "plans": plans,
        "link_state": check.status,              # ok | missing | invalid | expired
        "flash": {"kind": flash[0], "text": flash[1]} if flash else None,
        "user": None,
        "orders": [],
        "link_ttl_hours": cfg.link_ttl // 3600,
        "buy_label": "Choose plan",
    })

    if check.status == "missing":
        ctx["robots"] = "index, follow"                # the public plans page may be indexed; signed links never
        headers = {"Cache-Control": "public, max-age=15"}
    else:
        headers = {"Cache-Control": "no-store"}
    response_cookie = None

    if check.ok:
        uid = check.uid
        try:
            end = await state.store.premium_end(uid)
            admin = uid in await state.store.admin_ids(cfg.admin_ids)
            plan_name = await state.store.last_paid_plan(uid) if end else None
            orders = await state.store.user_orders(uid, 5)
        except StoreError:
            return message_page(request, 503, "Temporarily unavailable",
                                "Your account details cannot be loaded right now. Please try again in a minute.")

        ctx["user"] = {
            "uid": uid,
            "admin": admin,
            "active": bool(end),
            "plan_name": plan_name or "Premium",
            "left": plan_lib.format_left(end - time.time()) if end else "",
            "until": _date(end) if end else "",
        }
        ctx["orders"] = [{
            "id": o.get("order_id", ""),
            "plan": o.get("plan_name", ""),
            "price": plan_lib.format_price(o.get("price", 0), str(o.get("currency") or plan_lib.DEFAULT_CURRENCY)),
            "status": o.get("status", "pending"),
            "status_text": STATUS_TEXT.get(o.get("status"), "Pending"),
            "date": _date(o.get("created_at") or 0),
            "highlight": o.get("order_id") == query.get("order"),
        } for o in orders]
        ctx["buy_label"] = "Extend with this plan" if end else "Choose plan"

        cookie = request.cookies.get(CSRF_COOKIE)
        if not valid_csrf_cookie(cookie):
            cookie = new_csrf_cookie()
            response_cookie = cookie
        ctx["link"] = {"uid": uid, "exp": check.exp, "sig": query.get("sig")}
        ctx["csrf"] = csrf_token(cfg.secret, cookie)

    response = templates.TemplateResponse(request, "pricing.html", ctx, headers=headers)
    if response_cookie:
        response.set_cookie(CSRF_COOKIE, response_cookie, max_age=86400, httponly=True,
                            secure=cfg.secure_cookie, samesite="lax", path="/")
    return response


@router.post("/pricing/order")
async def create_order(request: Request):
    state = request.app.state
    cfg = state.cfg
    ip = _ip(request)

    if not state.order_limiter.allow(ip):
        return _redirect(cfg, None, "rate")

    form = await _read_form(request)
    if form is None:
        return message_page(request, 400, "Bad request", "The request could not be read.")

    # 1) the signed link: the only thing that says who this is
    link_params = {"uid": form.get("uid", ""), "exp": form.get("exp", ""), "sig": form.get("sig", "")}
    check = links.verify(cfg.secret, link_params["uid"], link_params["exp"], link_params["sig"])
    if not check.ok:
        return _redirect(cfg, None, "link")
    uid = check.uid

    # 2) CSRF: our own origin + the cookie/token pair
    if not origin_ok(request.headers, cfg.host) or not csrf_ok(
        cfg.secret, request.cookies.get(CSRF_COOKIE), form.get("csrf")
    ):
        return _redirect(cfg, link_params, "csrf")

    if not state.user_order_limiter.allow(str(uid)):
        return _redirect(cfg, link_params, "rate")

    # 3) the plan, with price and duration read from the bot's settings
    plan_id = form.get("plan_id", "")
    try:
        plan = None
        if PLAN_ID_RE.fullmatch(plan_id):
            plan = next((p for p in await state.store.plans() if p["id"] == plan_id and p["enabled"]), None)
        if plan is None:
            return _redirect(cfg, link_params, "plan")

        existing = await state.store.pending_for_plan(uid, plan_id)
        if existing:
            return _redirect(cfg, link_params, "exists", existing["order_id"])
        if await state.store.count_pending(uid) >= MAX_PENDING_ORDERS:
            return _redirect(cfg, link_params, "limit")

        now = time.time()
        order = {
            "order_id": "ORD-" + secrets.token_hex(5).upper(),
            "user_id": uid,
            "plan_id": plan["id"],
            "plan_name": plan["name"],
            "price": plan["price"],                      # price at purchase time
            "currency": plan["currency"],
            "duration": plan["duration"],
            "duration_seconds": plan_lib.parse_duration(plan["duration"]),
            "status": "pending",
            "provider": "",
            "provider_ref": "",
            "created_at": now,
            "updated_at": now,
        }
        provider = get_provider(cfg.provider)
        checkout = await provider.create_checkout(order)
        order["provider"] = checkout.provider
        order["provider_ref"] = checkout.reference
        await state.store.create_order(order)
        admins = await state.store.admin_ids(cfg.admin_ids)
    except StoreError:
        return _redirect(cfg, link_params, "busy")

    log.info("Order %s created: user %s, plan %s", order["order_id"], uid, plan["id"])

    async def tell_admins() -> None:
        delivered = await notify_admins(cfg.bot_token, admins, order)
        await state.store.set_notified(order["order_id"], delivered)

    task = asyncio.create_task(tell_admins())
    _background.add(task)
    task.add_done_callback(_background.discard)

    if checkout.redirect_url:                           # hosted payment page of a future provider
        return RedirectResponse(checkout.redirect_url, status_code=303)
    return _redirect(cfg, link_params, "ok", order["order_id"])
