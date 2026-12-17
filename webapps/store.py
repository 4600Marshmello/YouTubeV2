"""
webapps/store.py - the website's MongoDB access.

  * `settings` collection: READ ONLY. The bot saves the whole settings document (replace_one), so
    anything the website wrote there would be overwritten. The only call made on it is the
    find_one() in _settings(); plans, premium end times and sudo users are read from that document
    and cached for WEB_SETTINGS_TTL seconds, so edits made in /botsettings show up within seconds.
  * `orders` collection: the website's own. Orders are created here; the bot's Approve / Reject
    buttons change their status (services/database.py).
"""

from __future__ import annotations

import asyncio
import logging
import time

from webapps import plans as plan_lib

log = logging.getLogger("web")

SETTINGS_ID = "bot_settings"          # same document services/database.py saves
STALE_LIMIT = 120                     # keep serving the last good copy for this long if MongoDB is unreachable


class StoreError(Exception):
    """MongoDB (or the settings document) could not be read."""


class Store:
    def __init__(self, uri: str, db_name: str, settings_ttl: float = 3.0):
        self._uri = uri
        self._db_name = db_name
        self._ttl = max(0.5, float(settings_ttl))
        self._client = None
        self._db = None
        self._cache: dict | None = None
        self._cache_at = 0.0
        self._lock = asyncio.Lock()

    # ── lifecycle ────────────────────────────────────────────────────────
    async def start(self) -> None:
        if not self._uri:
            raise RuntimeError("MONGO_URI is not set: the website reads its plans from the bot's MongoDB.")
        from motor.motor_asyncio import AsyncIOMotorClient

        self._client = AsyncIOMotorClient(self._uri, serverSelectionTimeoutMS=5000, appname="pricing-site")
        self._db = self._client[self._db_name]
        try:
            await self._db.orders.create_index("order_id", unique=True)
            await self._db.orders.create_index([("user_id", 1), ("created_at", -1)])
        except Exception as exc:                  # MongoDB may come up later; the site retries on demand
            log.warning("Could not create the orders indexes yet: %s", type(exc).__name__)

    async def close(self) -> None:
        if self._client is not None:
            self._client.close()

    # ── bot settings document (read only) ────────────────────────────────
    async def _settings(self) -> dict:
        now = time.monotonic()
        if self._cache is not None and now - self._cache_at < self._ttl:
            return self._cache
        async with self._lock:
            now = time.monotonic()
            if self._cache is not None and now - self._cache_at < self._ttl:
                return self._cache
            try:
                doc = await self._db.settings.find_one(
                    {"_id": SETTINGS_ID},
                    {plan_lib.SETTINGS_KEY: 1, "premium": 1, "sudo_users": 1},
                )
            except Exception as exc:
                if self._cache is not None and now - self._cache_at < STALE_LIMIT:
                    log.warning("Settings read failed (%s) - using the last copy", type(exc).__name__)
                    return self._cache
                raise StoreError("settings unavailable") from exc
            self._cache = doc or {}
            self._cache_at = time.monotonic()
            return self._cache

    async def plans(self) -> list[dict]:
        """Valid plans in the admin's order (enabled and disabled)."""
        return plan_lib.normalize_plans((await self._settings()).get(plan_lib.SETTINGS_KEY))

    async def premium_end(self, user_id: int) -> float | None:
        """End time of the user's timed premium, None when there is none or it is over."""
        premium = (await self._settings()).get("premium")
        try:
            end = float(premium.get(str(user_id))) if isinstance(premium, dict) else 0.0
        except (TypeError, ValueError):
            end = 0.0
        return end if end > time.time() else None

    async def admin_ids(self, env_admins: list[int]) -> list[int]:
        """ADMIN_IDS from the environment + sudo users saved from /botsettings."""
        ids = list(env_admins)
        for raw in (await self._settings()).get("sudo_users") or []:
            try:
                uid = int(raw)
            except (TypeError, ValueError):
                continue
            if uid not in ids:
                ids.append(uid)
        return ids

    # ── orders ───────────────────────────────────────────────────────────
    def _orders(self):
        if self._db is None:
            raise StoreError("not started")
        return self._db.orders

    async def create_order(self, order: dict) -> None:
        try:
            await self._orders().insert_one(dict(order))
        except Exception as exc:
            raise StoreError("order not saved") from exc

    async def get_order(self, order_id: str) -> dict | None:
        try:
            return await self._orders().find_one({"order_id": order_id}, {"_id": 0})
        except Exception as exc:
            raise StoreError("orders unavailable") from exc

    async def user_orders(self, user_id: int, limit: int = 5) -> list[dict]:
        try:
            cursor = self._orders().find({"user_id": int(user_id)}, {"_id": 0}).sort("created_at", -1).limit(limit)
            return await cursor.to_list(length=limit)
        except Exception as exc:
            raise StoreError("orders unavailable") from exc

    async def count_pending(self, user_id: int) -> int:
        try:
            return await self._orders().count_documents({"user_id": int(user_id), "status": "pending"})
        except Exception as exc:
            raise StoreError("orders unavailable") from exc

    async def pending_for_plan(self, user_id: int, plan_id: str) -> dict | None:
        try:
            return await self._orders().find_one(
                {"user_id": int(user_id), "plan_id": plan_id, "status": "pending"}, {"_id": 0}
            )
        except Exception as exc:
            raise StoreError("orders unavailable") from exc

    async def last_paid_plan(self, user_id: int) -> str | None:
        try:
            doc = await self._orders().find_one(
                {"user_id": int(user_id), "status": "paid"}, {"plan_name": 1}, sort=[("updated_at", -1)]
            )
        except Exception as exc:
            raise StoreError("orders unavailable") from exc
        return (doc or {}).get("plan_name")

    async def set_notified(self, order_id: str, delivered: int) -> None:
        try:
            await self._orders().update_one({"order_id": order_id}, {"$set": {"admins_notified": int(delivered)}})
        except Exception as exc:
            log.warning("Could not record the notification result: %s", type(exc).__name__)
