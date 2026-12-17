"""
webapps/main.py - the pricing website (FastAPI). Runs as its own process, next to the bot's code:

    uvicorn webapps.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1

It reads the same .env / environment variables as the bot (MONGO_URI, DB_NAME, BOT_TOKEN, ADMIN_IDS,
WEB_SECRET, ...). Use ONE worker: the rate limits are kept in memory.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from webapps.routes import message_page, router
from webapps.security import RateLimiter
from webapps.store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("web")

BASE_DIR = Path(__file__).resolve().parent


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    secret: str            # WEB_SECRET - signs the links and the CSRF tokens (same value as the bot's)
    base_url: str          # WEB_BASE_URL - public address of this site, e.g. https://pricing.example.com
    host: str              # host[:port] of base_url
    secure_cookie: bool
    link_ttl: int          # seconds (WEB_LINK_TTL_HOURS)
    brand: str             # BOT_NAME
    bot_token: str         # BOT_TOKEN - only used to message the admins about new orders
    admin_ids: list        # ADMIN_IDS (sudo users are read from the bot's settings)
    provider: str          # WEB_PAYMENT_PROVIDER
    mongo_uri: str
    db_name: str
    settings_ttl: float


def load_config() -> Config:
    secret = os.environ.get("WEB_SECRET", "").strip()
    if len(secret) < 16:
        raise RuntimeError(
            "WEB_SECRET is missing or too short (use at least 16 random characters, e.g. "
            "`python -c \"import secrets; print(secrets.token_urlsafe(32))\"`). "
            "It must be the same value in the bot's environment and the website's."
        )
    base_url = os.environ.get("WEB_BASE_URL", "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if base_url and (parsed.scheme not in ("http", "https") or not parsed.netloc):
        raise RuntimeError("WEB_BASE_URL must look like https://pricing.example.com")
    return Config(
        secret=secret,
        base_url=base_url,
        host=parsed.netloc,
        secure_cookie=parsed.scheme == "https",
        link_ttl=max(1, min(168, _int("WEB_LINK_TTL_HOURS", 24))) * 3600,
        brand=(os.environ.get("BOT_NAME", "").strip() or "YT Downloader")[:40],
        bot_token=os.environ.get("BOT_TOKEN", "").strip(),
        admin_ids=[int(p) for p in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if p.isdigit()],
        provider=os.environ.get("WEB_PAYMENT_PROVIDER", "manual").strip().lower() or "manual",
        mongo_uri=os.environ.get("MONGO_URI", "").strip(),
        db_name=os.environ.get("DB_NAME", "yt_downloader_bot"),
        settings_ttl=float(os.environ.get("WEB_SETTINGS_TTL", "") or 3),
    )


def _asset_version() -> str:
    """Changes whenever a static file changes, so browsers cache the files but never use stale ones."""
    stamps = [int(p.stat().st_mtime) for p in (BASE_DIR / "static").glob("*") if p.is_file()]
    return str(max(stamps, default=0))


cfg = load_config()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await app.state.store.start()
    log.info("Pricing site ready (MongoDB %s, payments: %s)", cfg.db_name, cfg.provider)
    try:
        yield
    finally:
        await app.state.store.close()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.state.cfg = cfg
app.state.store = Store(cfg.mongo_uri, cfg.db_name, cfg.settings_ttl)
app.state.asset_v = _asset_version()
app.state.read_limiter = RateLimiter(limit=120, window=60)        # page views per IP
app.state.order_limiter = RateLimiter(limit=10, window=60)        # order attempts per IP
app.state.user_order_limiter = RateLimiter(limit=5, window=3600)  # orders per Telegram user

allowed_hosts = ["localhost", "127.0.0.1"]
if cfg.base_url:
    allowed_hosts.append(urlparse(cfg.base_url).hostname)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
app.add_middleware(GZipMiddleware, minimum_size=500)

_CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    headers = response.headers
    headers["Content-Security-Policy"] = _CSP
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    # The signed link is in the address: it must never travel to another site in a Referer header.
    headers["Referrer-Policy"] = "no-referrer"
    headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    if cfg.secure_cookie:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/static/"):
        headers["Cache-Control"] = "public, max-age=604800"
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    titles = {404: ("Page not found", "This page does not exist."),
              405: ("Not allowed", "This request is not allowed here.")}
    title, text = titles.get(exc.status_code, ("Something went wrong", "Please try again later."))
    return message_page(request, exc.status_code, title, text)


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    log.exception("Unhandled error on %s", request.url.path)
    return message_page(request, 500, "Something went wrong", "Please try again in a moment.")


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.include_router(router)
