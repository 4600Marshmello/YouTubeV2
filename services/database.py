"""
helpers/database.py — MongoDB (users, stats, callback cache), with an
in-memory fallback so the bot stays usable when MONGO_URI isn't set.
"""

import asyncio
import json
import logging
import os
import time

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument

from services import variables as config
from webapps import plans as plan_lib

log = logging.getLogger("bot")

# TTL for in-memory cache entries (video/playlist lookups), mirrors the Mongo
# TTL index below so behaviour is the same with or without a database.
_CACHE_TTL_SECONDS = 3600


class _TTLCache:
    """Tiny in-memory dict-based cache with per-key expiry, used as a
    fallback for video_cache/playlist_cache when MongoDB isn't configured."""

    def __init__(self, ttl_seconds: int = _CACHE_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._store: dict[str, tuple[float, dict]] = {}

    def _purge_expired(self) -> None:
        now = time.time()
        expired = [k for k, (exp, _) in self._store.items() if exp < now]
        for k in expired:
            self._store.pop(k, None)

    def set(self, key: str, data: dict) -> None:
        self._purge_expired()
        self._store[key] = (time.time() + self._ttl, {**data, "cached_at": time.time()})

    def get(self, key: str) -> dict | None:
        self._purge_expired()
        entry = self._store.get(key)
        return entry[1] if entry else None

    def delete(self, key: str) -> None:
        self._store.pop(key, None)


class Database:
    def __init__(self, uri: str, db_name: str):
        self._client = AsyncIOMotorClient(uri) if uri else None
        self._db = self._client[db_name] if self._client is not None else None
        # In-memory fallbacks — always created so cache_video/cache_playlist
        # work even without a database, per bot.py's "running without
        # persistent storage" warning. Users/stats/thumbnails still require
        # Mongo since they need to persist across restarts/deploys.
        self._video_cache = _TTLCache()
        self._playlist_cache = _TTLCache()

    @property
    def enabled(self) -> bool:
        return self._db is not None

    async def ensure_indexes(self) -> None:
        """Create TTL indexes so stale cache documents auto-expire. Call once
        at startup. No-op when running without MongoDB."""
        if not self.enabled:
            return
        try:
            await self._db.video_cache.create_index("cached_at", expireAfterSeconds=_CACHE_TTL_SECONDS)
            await self._db.playlist_cache.create_index("cached_at", expireAfterSeconds=_CACHE_TTL_SECONDS)
            log.info("MongoDB TTL indexes ensured on video_cache/playlist_cache (%ds).", _CACHE_TTL_SECONDS)
        except Exception as exc:
            log.warning("Failed to ensure TTL indexes: %s", exc)

    # ── users ────────────────────────────────────────────────────────
    async def add_user(self, user_id: int, name: str, username: str | None):
        if not self.enabled:
            return
        await self._db.users.update_one(
            {"_id": user_id},
            {
                "$set": {"name": name, "username": username},
                "$setOnInsert": {"joined_at": time.time()},
            },
            upsert=True,
        )

    async def all_user_ids(self) -> list[int]:
        if not self.enabled:
            return []
        return [doc["_id"] async for doc in self._db.users.find({}, {"_id": 1})]

    async def user_count(self) -> int:
        if not self.enabled:
            return 0
        return await self._db.users.count_documents({})

    # ── download stats ──────────────────────────────────────────────
    async def log_download(self, user_id: int, url: str, format_id: str):
        if not self.enabled:
            return
        await self._db.downloads.insert_one(
            {
                "user_id": user_id,
                "url": url,
                "format_id": format_id,
                "at": time.time(),
            }
        )

    async def download_count(self) -> int:
        if not self.enabled:
            return 0
        return await self._db.downloads.count_documents({})

    # ── callback cache (video info per short id) ────────────────────
    async def cache_video(self, key: str, data: dict):
        if not self.enabled:
            self._video_cache.set(key, data)
            return
        await self._db.video_cache.update_one(
            {"_id": key},
            {"$set": {**data, "cached_at": time.time()}},
            upsert=True,
        )

    async def get_cached_video(self, key: str) -> dict | None:
        if not self.enabled:
            return self._video_cache.get(key)
        return await self._db.video_cache.find_one({"_id": key})

    async def delete_cached_video(self, key: str):
        if not self.enabled:
            self._video_cache.delete(key)
            return
        await self._db.video_cache.delete_one({"_id": key})

    # ── thumbnails ───────────────────────────────────────────────────
    async def set_thumbnail(self, user_id: int, file_id: str):
        if not self.enabled:
            return
        await self._db.users.update_one(
            {"_id": user_id},
            {"$set": {"thumb_file_id": file_id}},
            upsert=True,
        )

    async def get_thumbnail(self, user_id: int) -> str | None:
        if not self.enabled:
            return None
        doc = await self._db.users.find_one({"_id": user_id}, {"thumb_file_id": 1})
        return doc.get("thumb_file_id") if doc else None

    # ── playlist cache (per short id) ───────────────────────────────
    async def cache_playlist(self, key: str, data: dict):
        if not self.enabled:
            self._playlist_cache.set(key, data)
            return
        await self._db.playlist_cache.update_one(
            {"_id": key},
            {"$set": {**data, "cached_at": time.time()}},
            upsert=True,
        )

    async def get_cached_playlist(self, key: str) -> dict | None:
        if not self.enabled:
            return self._playlist_cache.get(key)
        return await self._db.playlist_cache.find_one({"_id": key})

    async def delete_cached_playlist(self, key: str):
        if not self.enabled:
            self._playlist_cache.delete(key)
            return
        await self._db.playlist_cache.delete_one({"_id": key})

    # ── bot settings (used by helpers/settings_store.py) ──────────────
    async def load_settings(self) -> dict | None:
        """Settings saved from /botsettings, or None when nothing is saved / no MongoDB."""
        if not self.enabled:
            return None
        doc = await self._db.settings.find_one({"_id": "bot_settings"})
        if not doc:
            return None
        doc.pop("_id", None)
        return doc

    async def save_settings(self, data: dict) -> None:
        if not self.enabled:
            return
        await self._db.settings.replace_one(
            {"_id": "bot_settings"}, {"_id": "bot_settings", **data}, upsert=True
        )

    # ── uploaded cookies.txt, one document per platform ────────────────
    @staticmethod
    def _cookies_id(platform: str) -> str:
        # "cookies" is the id older versions used for YouTube, so it stays as it was
        return "cookies" if platform == "youtube" else f"cookies_{platform}"

    async def load_cookies(self, platform: str = "youtube") -> str | None:
        """The cookies.txt content saved from the bot, or None when nothing is saved / no MongoDB."""
        if not self.enabled:
            return None
        doc = await self._db.settings.find_one({"_id": self._cookies_id(platform)})
        return (doc or {}).get("content") or None

    async def save_cookies(self, content: str, platform: str = "youtube") -> None:
        if not self.enabled:
            return
        _id = self._cookies_id(platform)
        await self._db.settings.replace_one(
            {"_id": _id},
            {"_id": _id, "content": content, "updated": time.time()},
            upsert=True,
        )

    async def delete_cookies(self, platform: str = "youtube") -> None:
        if not self.enabled:
            return
        await self._db.settings.delete_one({"_id": self._cookies_id(platform)})


    # ── orders: created by the pricing website (webapps/), decided here with Approve / Reject ──
    async def get_order(self, order_id: str) -> dict | None:
        if not self.enabled:
            return None
        return await self._db.orders.find_one({"order_id": order_id}, {"_id": 0})

    async def decide_order(self, order_id: str, status: str, by: int) -> dict | None:
        """pending -> `status`, in one atomic step: when two admins press a button at the same time
        only one of them gets the order back, the other one gets None."""
        if not self.enabled:
            return None
        now = time.time()
        return await self._db.orders.find_one_and_update(
            {"order_id": order_id, "status": "pending"},
            {"$set": {"status": status, "updated_at": now, "resolved_at": now, "resolved_by": int(by)}},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
        )

    async def reopen_order(self, order_id: str, status: str) -> None:
        """Put an order back to pending (used when granting the plan failed right after approving)."""
        if not self.enabled:
            return
        await self._db.orders.update_one(
            {"order_id": order_id, "status": status},
            {"$set": {"status": "pending", "updated_at": time.time()},
             "$unset": {"resolved_at": "", "resolved_by": ""}},
        )

    # ── small named text values (e.g. the Cloudflare WARP account) ───────
    async def load_blob(self, name: str) -> str | None:
        if not self.enabled:
            return None
        doc = await self._db.settings.find_one({"_id": f"blob_{name}"})
        return (doc or {}).get("content") or None

    async def save_blob(self, name: str, content: str) -> None:
        if not self.enabled:
            return
        _id = f"blob_{name}"
        await self._db.settings.replace_one(
            {"_id": _id},
            {"_id": _id, "content": content, "updated": time.time()},
            upsert=True,
        )


db = Database(config.MONGO_URI, config.DB_NAME)


# ═════════════════════════════════════════════════════════════════════════════
#  Settings saved from the /botsettings panel  (used as `store.get(...)`, `store.set(...)`)
#
#  Where they live
#    • SESSION_DIR/settings.json   (always written; survives restarts if SESSION_DIR is a disk)
#    • MongoDB `settings` collection (when MONGO_URI is set; survives a Render redeploy)
#  bot.py calls `await init()` at start-up: it loads the saved values and applies them on top of
#  services/variables.py (log_channel, force_sub, news_channel, sudo users -> ADMIN_IDS).
# ═════════════════════════════════════════════════════════════════════════════




_FILE = os.path.join(config.SESSION_DIR, "settings.json")

# values from the environment / config.py, captured before anything is applied
_ENV = {
    "log_channel":  config.LOG_CHANNEL,
    "force_sub":    config.FORCE_SUB_CHANNEL,
    "news_channel": config.NEWS_CHANNEL_URL,
    "leech_dump_chat": config.LEECH_DUMP_CHAT,
}
_ENV_ADMINS = list(config.ADMIN_IDS)
_ENV_HELPERS = list(config.HELPER_TOKENS)

DEFAULT_NEWS_CHANNEL = config.NEWS_CHANNEL_URL
_DEFAULTS = {"news_channel": DEFAULT_NEWS_CHANNEL}

_data: dict = {}
_lock: asyncio.Lock | None = None
_tasks: set = set()


# ── permissions ──────────────────────────────────────────────────────────

def is_staff(user_id: int) -> bool:
    """Admins from ADMIN_IDS and sudo users (they are merged into config.ADMIN_IDS)."""
    return user_id in config.ADMIN_IDS


# ── load / save / apply ──────────────────────────────────────────────────

def _to_url(value: str) -> str:
    value = str(value).strip()
    if value.startswith("@") and len(value) > 1:
        return f"https://t.me/{value[1:]}"
    if value.lower().startswith(("t.me/", "telegram.me/")):
        return "https://" + value
    return value


def _apply() -> None:
    config.LOG_CHANNEL = _data.get("log_channel") or _ENV["log_channel"]
    config.FORCE_SUB_CHANNEL = _data.get("force_sub") or _ENV["force_sub"]
    config.NEWS_CHANNEL_URL = _to_url(_data.get("news_channel") or _ENV["news_channel"])

    sudo = [int(u) for u in _data.get("sudo_users", [])]
    config.ADMIN_IDS[:] = _ENV_ADMINS + [u for u in sudo if u not in _ENV_ADMINS]

    config.LEECH_DUMP_CHAT = _data.get("leech_dump_chat") or _ENV["leech_dump_chat"]
    saved_tokens = [str(t) for t in _data.get("helper_tokens", [])]
    config.HELPER_TOKENS[:] = _ENV_HELPERS + [t for t in saved_tokens if t not in _ENV_HELPERS]


def _read_file() -> dict:
    try:
        with open(_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_file() -> None:
    try:
        tmp = _FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_data, f)
        os.replace(tmp, _FILE)
    except Exception as exc:
        log.warning("Could not write %s: %s", _FILE, exc)


async def _save_db() -> None:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        try:
            await db.save_settings(json.loads(json.dumps(_data)))
        except Exception as exc:
            log.warning("Could not save settings to MongoDB: %s", exc)


def _persist() -> None:
    _write_file()
    if not db.enabled:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_save_db())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def init() -> None:
    """Load saved settings (MongoDB first, then the JSON file) and apply them."""
    global _data
    _data = _read_file()
    readable = not db.enabled           # True once we know the saved settings were really read
    if db.enabled:
        try:
            saved = await db.load_settings()
            readable = True
            if saved:
                _data = saved
            elif _data:
                await db.save_settings(json.loads(json.dumps(_data)))
        except Exception as exc:
            log.warning("Could not load settings from MongoDB: %s", exc)
    _apply()
    if readable:
        seed_plans()                    # first run only; never when MongoDB could not be read (it would overwrite)
    log.info("Bot settings loaded (%d saved value(s)).", len(_data))


# ── generic get / set ────────────────────────────────────────────────────

def get(key: str, default=None):
    value = _data.get(key)
    if value is None or value == "":
        return _DEFAULTS.get(key, default)
    return value


def set(key: str, value) -> None:  # noqa: A001 - same name the panel code uses
    """Save a value. None or '' clears it (falls back to the environment / default)."""
    if value is None or value == "":
        _data.pop(key, None)
    else:
        _data[key] = value
    _apply()
    _persist()


def get_log_channel():
    return _data.get("log_channel") or None


def get_maintenance() -> bool:
    return bool(_data.get("maintenance", False))


# ── sudo users (permanent, full admin access) ────────────────────────────

def get_sudo_users() -> list[int]:
    return [int(u) for u in _data.get("sudo_users", [])]


def add_sudo_user(user_id: int) -> None:
    users = get_sudo_users()
    if user_id not in users:
        users.append(user_id)
    _data["sudo_users"] = users
    _apply()
    _persist()


def remove_sudo_user(user_id: int) -> bool:
    users = get_sudo_users()
    if user_id not in users:
        return False
    users.remove(user_id)
    _data["sudo_users"] = users
    _apply()
    _persist()
    return True


def clear_sudo_users() -> None:
    _data["sudo_users"] = []
    _apply()
    _persist()


# ── helper bot tokens (Hyper-DL) ─────────────────────────────────────────
# Tokens from the HELPER_TOKENS environment variable are always kept; the ones below are the
# tokens added from /botsettings. config.HELPER_TOKENS holds both (see _apply).

def get_saved_helper_tokens() -> list[str]:
    """Only the tokens added from the panel (not the ones from the environment)."""
    return [str(t) for t in _data.get("helper_tokens", [])]


def get_env_helper_tokens() -> list[str]:
    return list(_ENV_HELPERS)


def add_helper_tokens(tokens: list[str]) -> tuple[int, int]:
    """Save new tokens. Returns (added, already_there)."""
    saved = get_saved_helper_tokens()
    added = dup = 0
    for token in tokens:
        if token in saved or token in _ENV_HELPERS:
            dup += 1
        else:
            saved.append(token)
            added += 1
    _data["helper_tokens"] = saved
    _apply()
    _persist()
    return added, dup


def remove_helper_tokens(tokens) -> int:
    """Remove panel-added tokens (any collection of token strings). Returns how many were removed."""
    saved = get_saved_helper_tokens()
    kept = [t for t in saved if t not in tokens]
    _data["helper_tokens"] = kept
    _apply()
    _persist()
    return len(saved) - len(kept)


def clear_helper_tokens() -> None:
    _data["helper_tokens"] = []
    _apply()
    _persist()


# ── timed premium users ──────────────────────────────────────────────────

def _premium_map() -> dict[str, float]:
    return _data.get("premium", {})


def get_timed_premium() -> dict[int, float]:
    """{user_id: end_timestamp} of premium users whose time is not over."""
    now = time.time()
    return {int(u): float(end) for u, end in _premium_map().items() if float(end) > now}


def set_timed_premium(user_id: int, seconds: int) -> float:
    end = time.time() + seconds
    premium = dict(_premium_map())
    premium[str(user_id)] = end
    _data["premium"] = premium
    _persist()
    return end


def remove_timed_premium(user_id: int) -> bool:
    premium = dict(_premium_map())
    existed = premium.pop(str(user_id), None) is not None
    _data["premium"] = premium
    _persist()
    return existed


def is_timed_premium(user_id: int) -> bool:
    end = _premium_map().get(str(user_id))
    return bool(end) and float(end) > time.time()


def extend_timed_premium(user_id: int, seconds: int) -> float:
    """Grant `seconds` of premium ON TOP of what the user has left (a purchase never shortens it).
    Uses set_timed_premium; returns the new end time."""
    left = max(0.0, float(_premium_map().get(str(user_id), 0) or 0) - time.time())
    return set_timed_premium(user_id, int(seconds + left))


# ── pricing plans (shared with the website: webapps/store.py reads this same settings document) ──

def get_plans() -> list[dict]:
    """Valid plans in the admin's order."""
    return plan_lib.normalize_plans(_data.get(plan_lib.SETTINGS_KEY))


def save_plans(plans: list[dict]) -> None:
    """Save the plans in the order given (renumbered 1, 2, 3 ...). The website sees it within seconds."""
    clean = [p for p in (plan_lib.normalize_plan(raw, i) for i, raw in enumerate(plans)) if p]
    _data[plan_lib.SETTINGS_KEY] = plan_lib.renumber(clean)[:plan_lib.MAX_PLANS]
    _persist()


def reset_plans() -> None:
    """Back to the three example plans."""
    save_plans(plan_lib.default_plans())


def seed_plans() -> bool:
    """First run: save the three example plans. Does nothing once the key exists (an admin who
    deleted every plan keeps an empty list)."""
    if plan_lib.SETTINGS_KEY in _data:
        return False
    reset_plans()
    log.info("Pricing: saved the %d example plans (edit them in /botsettings -> Set Variables -> Pricing).",
             len(_data[plan_lib.SETTINGS_KEY]))
    return True


# ═════════════════════════════════════════════════════════════════════════════
#  Cookies kept across restarts and redeploys  (used as `cookies_store.save(...)`)
#
#  There is one cookies file per platform (config.COOKIE_FILES). Every time cookies are saved in the bot
#  they are stored in up to three places:
#    1. config.COOKIES_FILE                what yt-dlp reads
#    2. SESSION_DIR/cookies.backup.txt     survives restarts when SESSION_DIR is a persistent disk
#    3. MongoDB `settings` collection      survives everything (needs MONGO_URI)
#  bot.py calls `await restore()` at start-up: the stored copy is written back to COOKIES_FILE.
# ═════════════════════════════════════════════════════════════════════════════




def _backup_file(platform: str = "youtube") -> str:
    name = "cookies.backup.txt" if platform == "youtube" else f"cookies_{platform}.backup.txt"
    return os.path.join(config.SESSION_DIR, name)


BACKUP_FILE = _backup_file("youtube")


def _read(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return None


def _write(path: str, content: str) -> None:
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


async def save(content: str, platform: str = "youtube") -> bool:
    """Store `content` in the backup layers (call it right after the cookies file was written).

    Returns True when the cookies reached MongoDB, i.e. they will survive a disk reset."""
    try:
        _write(_backup_file(platform), content)
    except Exception as exc:
        log.warning("Could not write the %s cookies backup: %s", platform, exc)

    if not db.enabled:
        return False
    try:
        await db.save_cookies(content, platform)
        return True
    except Exception as exc:
        log.warning("Could not save %s cookies to MongoDB: %s", platform, exc)
        return False


async def delete(platform: str = "youtube") -> None:
    """Reset: remove the cookies file, its disk backup and the MongoDB copy of one platform."""
    for path in (config.COOKIE_FILES[platform], _backup_file(platform)):
        try:
            os.remove(os.path.abspath(path))
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("Could not remove %s: %s", path, exc)
    if db.enabled:
        try:
            await db.delete_cookies(platform)
        except Exception as exc:
            log.warning("Could not delete %s cookies from MongoDB: %s", platform, exc)
    log.info("%s cookies reset.", platform)


async def _restore_one(platform: str) -> None:
    stored, source = None, ""
    if db.enabled:
        try:
            stored, source = await db.load_cookies(platform), "MongoDB"
        except Exception as exc:
            log.warning("Could not load %s cookies from MongoDB: %s", platform, exc)
    if not (stored and stored.strip()):
        stored, source = _read(_backup_file(platform)), "disk backup"

    cookie_file = config.COOKIE_FILES[platform]
    current = _read(cookie_file)
    dest = os.path.abspath(cookie_file)

    if stored and stored.strip():
        if current != stored:
            try:
                _write(cookie_file, stored)
                log.info("%s cookies restored from the %s -> %s", platform, source, dest)
            except Exception as exc:
                log.warning("Could not restore %s cookies to %s: %s", platform, dest, exc)
        else:
            log.info("%s cookies are in place (%s copy matches %s).", platform, source, dest)
        await save(stored, platform)    # make sure every layer holds the copy (e.g. MongoDB added later)
    elif current and current.strip():
        durable = await save(current, platform)
        log.info(
            "Existing %s cookies at %s backed up (%s).",
            platform, dest, "MongoDB + disk" if durable else "disk only - set MONGO_URI to keep them permanently",
        )
    elif platform == "youtube":
        log.info("No cookies saved yet (upload one from /botsettings -> Set Variables -> Cookies).")


async def restore() -> None:
    """Startup: put the stored cookies of every platform back at their cookies file (see module docstring)."""
    for platform in config.COOKIE_FILES:
        await _restore_one(platform)
