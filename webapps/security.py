"""
webapps/security.py - rate limiting, CSRF protection and request checks (standard library only).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections import deque
from urllib.parse import urlparse

CSRF_COOKIE = "csrf"
_CSRF_COOKIE_RE = re.compile(r"[0-9a-f]{32}")


class RateLimiter:
    """At most `limit` hits per `window` seconds for each key (in memory, per process).
    Run the site with ONE uvicorn worker, or the limits apply per worker."""

    def __init__(self, limit: int, window: float, max_keys: int = 20000):
        self.limit = int(limit)
        self.window = float(window)
        self.max_keys = int(max_keys)
        self._hits: dict[str, deque] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        if len(self._hits) > self.max_keys:
            for k in [k for k, q in self._hits.items() if not q or now - q[-1] > self.window]:
                self._hits.pop(k, None)
            if len(self._hits) > self.max_keys:
                self._hits.clear()                      # under attack: forget everyone rather than grow
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


# ── CSRF (double submit): a random cookie + a form token derived from it with the secret ──

def new_csrf_cookie() -> str:
    return secrets.token_hex(16)


def valid_csrf_cookie(value: str | None) -> bool:
    return bool(value) and bool(_CSRF_COOKIE_RE.fullmatch(value))


def csrf_token(secret: str, cookie: str) -> str:
    return hmac.new(secret.encode("utf-8"), b"csrf:" + cookie.encode("ascii"), hashlib.sha256).hexdigest()


def csrf_ok(secret: str, cookie: str | None, token: str | None) -> bool:
    if not valid_csrf_cookie(cookie) or not isinstance(token, str):
        return False
    return hmac.compare_digest(csrf_token(secret, cookie), token)


def origin_ok(headers, expected_host: str) -> bool:
    """A POST must come from our own pages: the Origin header (when sent) has to be our host."""
    origin = headers.get("origin")
    if origin:
        return urlparse(origin).netloc.lower() == expected_host.lower()
    site = headers.get("sec-fetch-site")
    return not site or site in ("same-origin", "none")
