"""
webapps/links.py - signed pricing links, shared by the bot (creates them) and the website (checks them).

    /pricing?uid=<telegram user id>&exp=<unix time>&sig=<hex HMAC-SHA256>

The signature covers the user id AND the expiry, keyed with WEB_SECRET, so a link can neither be
edited to another user nor kept alive after it has expired. Only the standard library is used:
the bot imports this module without needing any of the website's packages.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from typing import NamedTuple
from urllib.parse import urlencode

DEFAULT_TTL = 24 * 3600          # links last 24 h unless WEB_LINK_TTL_HOURS says otherwise
MAX_TTL = 7 * 24 * 3600          # a link claiming to live longer than this is rejected as invalid

_UID_RE = re.compile(r"[0-9]{1,15}")
_EXP_RE = re.compile(r"[0-9]{9,11}")
_SIG_RE = re.compile(r"[0-9a-f]{64}")


class LinkCheck(NamedTuple):
    status: str                  # "ok" | "missing" | "invalid" | "expired"
    uid: int | None              # only set when status == "ok"
    exp: int | None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def sign(secret: str, uid: int, exp: int) -> str:
    """Hex HMAC-SHA256 of 'pricing:<uid>:<exp>' (the prefix keeps the key usable for other purposes)."""
    return hmac.new(
        secret.encode("utf-8"),
        f"pricing:{int(uid)}:{int(exp)}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def build_url(base_url: str, secret: str, uid: int, ttl: int = DEFAULT_TTL,
              now: float | None = None, path: str = "/pricing") -> str:
    """Signed link for one Telegram user."""
    exp = int((time.time() if now is None else now) + max(60, min(int(ttl), MAX_TTL)))
    query = urlencode({"uid": int(uid), "exp": exp, "sig": sign(secret, uid, exp)})
    return f"{base_url.rstrip('/')}{path}?{query}"


def verify(secret: str, uid, exp, sig, now: float | None = None) -> LinkCheck:
    """Check the three query values of a link. Never trusts `uid` unless the signature matches."""
    if uid is None and exp is None and sig is None:
        return LinkCheck("missing", None, None)
    if not secret or not isinstance(uid, str) or not isinstance(exp, str) or not isinstance(sig, str):
        return LinkCheck("invalid", None, None)
    if not (_UID_RE.fullmatch(uid) and _EXP_RE.fullmatch(exp) and _SIG_RE.fullmatch(sig)):
        return LinkCheck("invalid", None, None)

    expected = sign(secret, int(uid), int(exp))
    if not hmac.compare_digest(expected, sig):                 # constant-time comparison
        return LinkCheck("invalid", None, None)

    current = time.time() if now is None else now
    if int(exp) > current + MAX_TTL:
        return LinkCheck("invalid", None, None)
    if int(exp) < current:
        return LinkCheck("expired", None, None)
    return LinkCheck("ok", int(uid), int(exp))
