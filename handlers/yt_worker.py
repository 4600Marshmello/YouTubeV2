from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp

from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.utils import DownloadError, update_url_query

try:
    from yt_dlp.utils import LazyList
except ImportError:  # very old yt-dlp
    LazyList = None


from services import variables as config


MIB = 1024 * 1024
GIB = 1024 * MIB

JOB = {}
ROOT = None
COOKIE_FILE = None
NODE_PATH = None

# File in the task folder that carries the probe's extraction to the download worker.
PROBE_INFO_NAME = "probe_info.json"

# Fragment size used to rebuild ranged DASH ("dashy") fragment lists from stored probe data.
DASHY_FRAGMENT_SIZE = 10 * MIB

# True when yt-dlp's preprocessed-player cache was switched on for this worker.
PLAYER_CACHE = False

# Proxy used by the current attempt ("" = direct connection) and its position in proxy_list().
ACTIVE_PROXY = ""
PROXY_INDEX = 0

# How many "YouTube blocks this IP" answers (HTTP 429 / 403, bot check) this worker has seen.
BLOCK_HITS = 0

# Client sets that may fail with a block answer through one connection before the remaining
# sets are skipped: when the IP is blocked every client fails, and every extra request keeps
# YouTube's rate limit going for longer.
BLOCKED_ATTEMPT_LIMIT = 3

_BLOCK_MARKERS = (
    "http error 429",
    "too many requests",
    "http error 403",
    "403: forbidden",
    "sign in to confirm",
    "not a bot",
)

STAGE = "Initialization"
LAST_PROGRESS = 0.0

STREAM_TOTALS = {}
STREAM_DONE = {}

DIAGNOSTIC_ERRORS = []
DIAGNOSTIC_WARNINGS = []

MAX_DIAGNOSTICS = 20

PARTIAL_SUFFIXES = (
    ".part",
    ".ytdl",
    ".tmp",
)

STANDARD_HEIGHTS = (
    144,
    240,
    360,
    480,
    720,
    1080,
    1440,
    2160,
    4320,
)


class WorkerError(Exception):
    pass


def emit(event, **values):
    print(
        json.dumps(
            {
                "event": event,
                **values,
            },
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ),
        flush=True,
    )


def sanitize(value, limit=1200):
    text = str(value or "")

    text = re.sub(
        r"\x1b\[[0-9;]*[A-Za-z]",
        "",
        text,
    )

    text = re.sub(
        r"(?im)^\s*"
        r"(cookie|set-cookie|authorization|proxy-authorization)"
        r"\s*[:=].*$",
        "[sensitive header removed]",
        text,
    )

    text = re.sub(
        r"(?i)\b(?:https?|socks4a?|socks5h?)://"
        r"[^\s<>\"']+",
        "[URL removed]",
        text,
    )

    text = re.sub(
        r"(?i)\b("
        r"SID|HSID|SSID|APISID|SAPISID|LOGIN_INFO|"
        r"__Secure-[A-Za-z0-9_-]+|"
        r"authorization|cookie|access_token|"
        r"refresh_token|po_token|token|signature|sig"
        r")\s*=\s*[^&\s;,]+",
        r"\1=[REDACTED]",
        text,
    )

    text = re.sub(
        r"[A-Za-z0-9_-]{80,}",
        "[opaque value removed]",
        text,
    )

    if ROOT:
        text = text.replace(
            str(ROOT),
            "[task directory]",
        )

    if COOKIE_FILE:
        text = text.replace(
            str(COOKIE_FILE),
            "[cookie file]",
        )

    source = JOB.get("cookie_source")

    if source:
        text = text.replace(
            str(source),
            "[cookie source]",
        )

    text = " ".join(text.split())

    return text[:limit]


def diagnostic(message):
    emit(
        "diagnostic",
        message=sanitize(message),
    )


def warning(message):
    message = sanitize(message)

    if message:
        emit(
            "warning",
            message=message,
        )


def remember(collection, message):
    message = sanitize(message)

    if message and message not in collection:
        collection.append(message)

    if len(collection) > MAX_DIAGNOSTICS:
        del collection[0]


def set_stage(stage):
    global STAGE

    STAGE = stage

    diagnostic(
        f"Stage: {stage}"
    )


def count_block(text):
    global BLOCK_HITS

    lower = (text or "").lower()

    if any(marker in lower for marker in _BLOCK_MARKERS):
        BLOCK_HITS += 1


class WorkerLogger:
    def debug(self, message):
        text = str(message or "").strip()

        if text.startswith("[debug]"):
            return

        lower = text.lower()

        if any(
            marker in lower
            for marker in (
                "downloading webpage",
                "downloading player",
                "downloading api json",
                "downloading player api json",
                "downloading javascript",
                "extracting url",
                "extracting information",
                "solving js challenges",
            )
        ):
            diagnostic(text)

    def info(self, message):
        self.debug(message)

    def warning(self, message):
        text = sanitize(message)

        if text:
            count_block(text)

            remember(
                DIAGNOSTIC_WARNINGS,
                text,
            )

            warning(
                f"yt-dlp warning: {text}"
            )

    def error(self, message):
        text = sanitize(message)

        if text:
            count_block(text)

            remember(
                DIAGNOSTIC_ERRORS,
                text,
            )

            warning(
                f"yt-dlp error: {text}"
            )


def exception_details(error):
    pending = [error]
    visited = set()
    result = []

    while pending and len(visited) < 20:
        current = pending.pop(0)

        if not isinstance(current, BaseException):
            continue

        identity = id(current)

        if identity in visited:
            continue

        visited.add(identity)

        text = sanitize(
            str(current),
            1000,
        )

        if text:
            entry = (
                f"{type(current).__name__}: {text}"
            )

            if entry not in result:
                result.append(entry)

        exc_info = getattr(
            current,
            "exc_info",
            None,
        )

        if (
            isinstance(exc_info, tuple)
            and len(exc_info) >= 2
            and isinstance(exc_info[1], BaseException)
        ):
            pending.append(exc_info[1])

        for attribute in (
            "cause",
            "__cause__",
            "__context__",
        ):
            nested = getattr(
                current,
                attribute,
                None,
            )

            if isinstance(nested, BaseException):
                pending.append(nested)

    return result


def full_error_text(error):
    details = exception_details(error)

    details.extend(
        DIAGNOSTIC_ERRORS[-5:]
    )

    return " | ".join(details)


def classify_error(error):
    if isinstance(error, WorkerError):
        return str(error)

    text = full_error_text(error).lower()

    if (
        "http error 429" in text
        or "too many requests" in text
    ):
        return (
            "YouTube blocked or rate-limited the server IP "
            "(HTTP 429). Configure YTDLP_PROXY with a trusted "
            "residential proxy and retry later."
        )

    if (
        "http error 403" in text
        or "403 forbidden" in text
    ):
        if (
            "api page" in text
            or "player response" in text
            or "extract" in text
        ):
            return (
                "YouTube rejected the server IP during player "
                "extraction (HTTP 403). Configure YTDLP_PROXY "
                "and use fresh cookies from the same proxy IP."
            )

        return (
            "YouTube refused the media request (HTTP 403). "
            "The configured proxy, cookies or PO token may be "
            "invalid or expired."
        )

    if (
        "sign in to confirm" in text
        or "not a bot" in text
        or "login required" in text
    ):
        return (
            "YouTube rejected the authenticated session. "
            "Export fresh cookies from the same IP used by "
            "YTDLP_PROXY."
        )

    if (
        "po token" in text
        or "proof of origin" in text
    ):
        return (
            "YouTube requires a current PO token. Configure "
            "YTDLP_PO_TOKEN and YTDLP_PO_TOKEN_TYPE."
        )

    if (
        "javascript" in text
        or "challenge solving" in text
        or "signature extraction" in text
        or "nsig extraction" in text
    ):
        return (
            "YouTube JavaScript challenge processing failed. "
            "Check Node.js and yt-dlp-ejs."
        )

    if (
        "requested format" in text
        or "no video formats" in text
        or "no formats" in text
        or "failed to extract any player response" in text
    ):
        return (
            "YouTube returned no usable player formats. "
            "This commonly occurs when the server IP is blocked "
            "or the selected client requires a PO token."
        )

    if (
        "cookies are no longer valid" in text
        or "cookies have expired" in text
        or "cookies have been rotated" in text
    ):
        return (
            "The YouTube cookies are expired or rotated. "
            "Upload fresh Netscape cookies through /botsettings."
        )

    if (
        "members-only" in text
        or "join this channel" in text
        or "members only" in text
    ):
        return (
            "This video is for channel members only. Upload cookies "
            "of an account that is a member through /botsettings."
        )

    if (
        "confirm your age" in text
        or "age-restricted" in text
        or "inappropriate for some users" in text
    ):
        return (
            "This video is age-restricted. Upload cookies of an "
            "adult YouTube account through /botsettings."
        )

    if (
        "live event will begin" in text
        or "premieres in" in text
        or "this live event" in text
    ):
        return (
            "This is a live stream or an upcoming premiere. "
            "It can be downloaded after it has ended."
        )

    if (
        "video unavailable" in text
        or "has been removed" in text
        or "no longer available" in text
        or "copyright" in text
        or "not available in your country" in text
        or "geo restricted" in text
    ):
        return (
            "This video is unavailable (removed, blocked by copyright "
            "or not available in the server's country)."
        )

    if "private video" in text:
        return (
            "This video is private or unavailable to the "
            "authenticated YouTube account."
        )

    if "no space left" in text or "errno 28" in text:
        return "Insufficient server disk space."

    if (
        "timed out" in text
        or "timeout" in text
        or "connection reset" in text
        or "connection refused" in text
        or "name resolution" in text
    ):
        return (
            "The network connection to YouTube failed. "
            "Check the proxy and the server network access."
        )

    if "ffmpeg" in text:
        return "FFmpeg could not process the selected streams."

    return (
        f"{STAGE} failed ({type(error).__name__}). "
        "Check the server diagnostic log."
    )



def dependency_version(package):
    try:
        return version(package)

    except PackageNotFoundError:
        raise WorkerError(
            f"{package} is not installed. Rebuild the Docker image."
        ) from None


def verify_dependencies():
    global NODE_PATH

    set_stage("Dependency verification")

    diagnostic(
        "yt-dlp version: "
        + dependency_version("yt-dlp")
    )

    try:
        diagnostic(
            "yt-dlp-ejs version: "
            + version("yt-dlp-ejs")
        )

    except PackageNotFoundError:
        warning(
            "yt-dlp-ejs is not installed. YouTube JavaScript "
            "challenges may fail. Rebuild the Docker image."
        )

    NODE_PATH = shutil.which("node")

    if not NODE_PATH:
        warning(
            "Node.js is missing. YouTube JavaScript challenges "
            "may fail and only a few formats may be returned."
        )

    else:
        try:
            result = subprocess.run(
                [
                    NODE_PATH,
                    "--version",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )

            node_version = result.stdout.strip()

            match = re.search(
                r"v?(\d+)\.",
                node_version,
            )

            if not match or int(match.group(1)) < 22:
                warning(
                    "Node.js 22 or newer is recommended "
                    f"(found {node_version})."
                )

            diagnostic(
                f"Node.js version: {node_version}"
            )

        except (
            OSError,
            subprocess.SubprocessError,
        ):
            warning(
                "Node.js could not be executed."
            )

            NODE_PATH = None

    for executable in (
        "ffmpeg",
        "ffprobe",
    ):
        if not shutil.which(executable):
            raise WorkerError(
                f"{executable} is missing from the server."
            )

    diagnostic(
        "FFmpeg and FFprobe available."
    )


def prepare_cookies():
    """Isolated copy of the YouTube cookies, or None when there are no usable cookies.

    Cookies are optional: public videos, Shorts and playlists work without them. A missing,
    empty or broken file is reported in the log and the download goes on without cookies."""
    set_stage("Cookie validation")

    raw_source = JOB.get("cookie_source") or ""

    if not raw_source:
        diagnostic("No YouTube cookie file configured.")
        return None

    source = Path(
        raw_source
    ).expanduser().resolve()

    destination = ROOT / "youtube.cookies.txt"

    if not source.is_file():
        diagnostic(
            "No YouTube cookies uploaded - continuing without cookies. "
            "Age-restricted and members-only videos need cookies (/botsettings)."
        )
        return None

    try:
        content = source.read_text(
            encoding="utf-8-sig"
        )

    except UnicodeDecodeError:
        warning("The YouTube cookie file is not UTF-8 text - ignored.")
        return None

    except OSError:
        warning("The YouTube cookie file cannot be read - ignored.")
        return None

    if not content.strip():
        warning("The YouTube cookie file is empty - ignored.")
        return None

    content = (
        content.replace("\r\n", "\n")
        .replace("\r", "\n")
        .lstrip("\n")
    )

    if not content.startswith(
        (
            "# Netscape HTTP Cookie File",
            "# HTTP Cookie File",
        )
    ):
        content = "# Netscape HTTP Cookie File\n" + content

    if not content.endswith("\n"):
        content += "\n"

    try:
        descriptor = os.open(
            destination,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC,
            0o600,
        )

        with os.fdopen(
            descriptor,
            "w",
            encoding="utf-8",
            newline="\n",
        ) as output:
            output.write(content)

        destination.chmod(0o600)

    except OSError:
        warning("Unable to create the isolated cookie copy - continuing without cookies.")
        return None

    try:
        jar = YoutubeDLCookieJar(
            str(destination)
        )

        jar.load()

    except Exception:
        warning("yt-dlp could not parse the cookie file - continuing without cookies.")

        with contextlib.suppress(OSError):
            destination.unlink(missing_ok=True)

        return None

    youtube_cookies = []

    for cookie in jar:
        domain = (
            cookie.domain or ""
        ).lower().lstrip(".")

        if (
            domain == "youtube.com"
            or domain.endswith(".youtube.com")
        ):
            youtube_cookies.append(cookie)

    valid = [
        cookie
        for cookie in youtube_cookies
        if cookie.value
        and not cookie.is_expired()
    ]

    if not valid:
        warning(
            "The cookie file has no valid YouTube cookies - continuing without cookies."
        )

        with contextlib.suppress(OSError):
            destination.unlink(missing_ok=True)

        return None

    diagnostic(
        "YouTube cookie file validated. "
        f"Entries: {len(youtube_cookies)}. "
        f"Non-expired: {len(valid)}."
    )

    return destination


def environment_value(name):
    value = os.getenv(name, "").strip()

    if not value:
        return ""

    return value


def _read_text(path):
    try:
        return Path(path).read_text().strip()

    except OSError:
        return ""


def cpu_limit():
    """CPUs this container may really use (cgroup quota), else the host CPU count."""
    text = _read_text("/sys/fs/cgroup/cpu.max")

    if text:
        parts = text.split()

        if len(parts) == 2 and parts[0] != "max":
            with contextlib.suppress(ValueError, ZeroDivisionError):
                return max(0.1, int(parts[0]) / int(parts[1]))

    quota = _read_text("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    period = _read_text("/sys/fs/cgroup/cpu/cpu.cfs_period_us")

    with contextlib.suppress(ValueError, ZeroDivisionError):
        if quota and period and int(quota) > 0:
            return max(0.1, int(quota) / int(period))

    try:
        return float(len(os.sched_getaffinity(0)))

    except (AttributeError, OSError):
        return float(os.cpu_count() or 1)


def memory_limit():
    """Bytes of RAM this container may use (cgroup limit), else the host total, 0 = unknown."""
    for path in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        text = _read_text(path)

        if text and text != "max":
            with contextlib.suppress(ValueError):
                value = int(text)

                if 0 < value < (1 << 60):
                    return value

    try:
        import psutil

        return int(psutil.virtual_memory().total)

    except Exception:
        return 0


def fragment_connections():
    """Parallel connections for one stream (YTDLP_CONCURRENT_FRAGMENTS, 0 = automatic)."""
    configured = int(
        getattr(
            config,
            "YTDLP_CONCURRENT_FRAGMENTS",
            0,
        ) or 0
    )

    if configured > 0:
        return max(1, min(16, configured))

    cpus = cpu_limit()
    memory = memory_limit()

    connections = max(
        4,
        min(16, int(round(cpus * 4))),
    )

    if memory and memory < 600 * MIB:
        connections = min(connections, 4)

    elif memory and memory < 1200 * MIB:
        connections = min(connections, 8)

    return connections


def chunk_size():
    size = int(
        getattr(
            config,
            "YTDLP_CHUNK_SIZE_MB",
            0,
        ) or 0
    )

    return (size or 10) * MIB


def _configured_clients():
    """Player clients set in the environment (YTDLP_PLAYER_CLIENT, or YT_PLAYER_CLIENTS
    from services/variables.py - both names are read, comma separated)."""
    raw = (
        environment_value("YTDLP_PLAYER_CLIENT")
        or environment_value("YT_PLAYER_CLIENTS")
        or str(getattr(config, "YT_PLAYER_CLIENTS", "") or "")
    )
    return [item.strip() for item in raw.split(",") if item.strip()]


# Errors that mean "this client got no formats", not "this video is broken".
_RETRYABLE_MARKERS = (
    "no video formats",
    "no formats",
    "requested format is not available",
    "failed to extract any player response",
    "no usable media formats",
    "no compatible video stream",
    "no compatible audio stream",
    "no selected media streams",
    "sign in to confirm",
    "not a bot",
    "login required",
    "http error 403",
    "403 forbidden",
    "po token",
    "only images are available",
)

# Errors that no other client, connection mode or retry can fix.
_FATAL_MARKERS = (
    "private video",
    "video unavailable",
    "has been removed",
    "no longer available",
    "copyright",
    "members-only",
    "members only",
    "join this channel",
    "live event will begin",
    "premieres in",
    "not available in your country",
    "geo restricted",
    "confirm your age",
    "no space left",
    "errno 28",
    "insufficient disk space",
)

_NETWORK_MARKERS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "connection refused",
    "remote end closed",
    "broken pipe",
    "temporary failure",
    "name resolution",
    "incompleteread",
    "incomplete read",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "unable to download",
    "giving up after",
    "did not get any data",
    "content too short",
    "fragment",
)


def _has_marker(text, markers):
    text = (text or "").lower()
    return any(marker in text for marker in markers)


def _retryable_failure(text):
    return _has_marker(text, _RETRYABLE_MARKERS) and not _has_marker(text, _FATAL_MARKERS)


def _fatal_failure(text):
    return _has_marker(text, _FATAL_MARKERS)


def _network_failure(text):
    return _has_marker(text, _NETWORK_MARKERS) and not _has_marker(text, _FATAL_MARKERS)


def proxy_list():
    """YTDLP_PROXIES or YTDLP_PROXY, several proxies separated by commas / spaces / new lines.
    They are tried one after the other when YouTube blocks one (HTTP 429 / 403)."""
    raw = (
        environment_value("YTDLP_PROXIES")
        or environment_value("YTDLP_PROXY")
        or str(getattr(config, "YTDLP_PROXY", "") or "")
    )

    items = [
        item.strip()
        for item in re.split(r"[,\s]+", raw)
        if item.strip()
    ]

    return items or [""]


def proxy_order():
    """Proxy indexes to try: the one that worked for the menu first, then the others."""
    proxies = proxy_list()

    preferred = JOB.get("proxy_index")

    order = list(range(len(proxies)))

    if isinstance(preferred, int) and 0 <= preferred < len(proxies):
        order.remove(preferred)
        order.insert(0, preferred)

    return proxies, order


def use_proxy(proxies, index):
    global ACTIVE_PROXY
    global PROXY_INDEX

    PROXY_INDEX = index
    ACTIVE_PROXY = proxies[index]

    if len(proxies) > 1:
        diagnostic(f"Using proxy {index + 1} of {len(proxies)}.")


def ip_blocked():
    """True when YouTube answered this attempt with HTTP 429 / 403 (the server IP is blocked)."""
    text = " ".join(DIAGNOSTIC_WARNINGS + DIAGNOSTIC_ERRORS).lower()

    return (
        "http error 429" in text
        or "too many requests" in text
        or "http error 403" in text
        or "403: forbidden" in text
    )


def blocked_message(failures):
    if not ip_blocked():
        return (
            "YouTube returned no usable player formats with any client set ("
            + " | ".join(failures[-4:])
            + "). This commonly occurs when the server IP is blocked or a PO token is required."
        )

    proxies = [item for item in proxy_list() if item]

    if proxies:
        return (
            "[ip-blocked] YouTube is blocking every configured proxy (HTTP 429 / 403 on every player "
            "client). Use residential or mobile proxies in YTDLP_PROXY, and export fresh "
            "cookies from a browser that uses the same proxy."
        )

    return (
        "[ip-blocked] YouTube is blocking this server's IP address (HTTP 429 / 403 on every player "
        "client). Datacenter IPs (Render, Koyeb, Heroku ...) are often blocked. Set "
        "YTDLP_PROXY to a residential or mobile proxy (http://user:pass@host:port; several "
        "separated by commas are tried in turn) and export fresh cookies from a browser "
        "that uses the same proxy."
    )


def client_candidates():
    """(player clients, use cookies) tried in order until one returns usable formats.

    A single fixed client fails with "no usable player formats" whenever YouTube
    decides that client needs a PO token, so several sets are tried before giving up.
    yt-dlp silently skips clients that cannot use cookies (android_vr, tv_simply ...)
    while a cookie file is loaded, so those are tried again WITHOUT cookies - from a
    flagged server IP they are often the only clients that still return formats.
    The set that worked while the menu was built (JOB["clients"]) is tried first."""
    order = []

    preferred = JOB.get("clients")

    if isinstance(preferred, list):
        order.append((
            [str(item) for item in preferred if str(item).strip()],
            bool(JOB.get("use_cookies", True)),
        ))

    configured = _configured_clients()

    if configured:
        order.append((configured, True))
        order.append((configured, False))

    if environment_value("YTDLP_PO_TOKEN"):
        # A configured PO token is bound to one client (mweb.gvs by default): try that one early.
        token_client = (
            environment_value("YTDLP_PO_TOKEN_TYPE") or "mweb.gvs"
        ).split(".")[0]
        order.append(([token_client], True))

    # yt-dlp's own defaults first, then clients that usually work without a PO token.
    order.extend([
        ([], True),
        ([], False),
        (["android_vr"], False),
        (["tv"], True),
        (["tv_simply"], False),
        (["web_safari"], True),
        (["web_embedded"], False),
        (["mweb"], True),
    ])

    unique = []

    for clients, cookies in order:
        entry = (clients, bool(cookies and COOKIE_FILE))

        if entry not in unique:
            unique.append(entry)

    return unique


class BlockTracker:
    """Counts client sets that failed with a block answer through the current connection."""

    def __init__(self):
        self.blocked = 0
        self.hits = BLOCK_HITS

    def start(self):
        self.hits = BLOCK_HITS

    def failed(self):
        """Record a failed client set; True = give up on this connection."""
        if BLOCK_HITS > self.hits:
            self.blocked += 1

        if self.blocked >= BLOCKED_ATTEMPT_LIMIT:
            warning(
                f"YouTube blocked {self.blocked} client sets in a row through this "
                "connection (HTTP 429 / 403) - skipping the remaining ones."
            )

            return True

        return False


def candidate_label(clients, cookies):
    label = ",".join(clients) if clients else "yt-dlp default"

    if COOKIE_FILE and not cookies:
        label += " (no cookies)"

    if len(proxy_list()) > 1:
        label += f" [proxy {PROXY_INDEX + 1}]"

    return label


def build_extractor_args(clients=None, dashy=False):
    # clients=None (playlist extraction) keeps the old behaviour: use whatever is configured.
    if clients is None:
        clients = _configured_clients()

    youtube = {}

    if clients:
        youtube["player_client"] = list(clients)

    if dashy:
        # Plain HTTPS formats become 10 MB ranged DASH fragments, which yt-dlp
        # then fetches over several connections at once (no YouTube throttling).
        youtube["formats"] = ["dashy"]

    po_token = environment_value("YTDLP_PO_TOKEN")
    po_token_type = environment_value("YTDLP_PO_TOKEN_TYPE") or "mweb.gvs"

    if po_token and (
        not clients or po_token_type.split(".")[0] in clients
    ):
        youtube["po_token"] = [f"{po_token_type}+{po_token}"]
        diagnostic("YouTube PO token configured.")
    elif po_token:
        diagnostic(
            "YouTube PO token skipped for client set "
            + ",".join(clients) + "."
        )

    diagnostic(
        "YouTube player clients: "
        + (", ".join(clients) if clients else "yt-dlp default")
    )

    return {"youtube": youtube} if youtube else {}


def _backoff(attempt):
    return min(
        30.0,
        float(2 ** max(0, int(attempt or 0))),
    )


def cache_directory_path():
    """yt-dlp cache shared by all tasks (solved YouTube JS challenges, player data).

    It used to live inside each task folder and was deleted after every task, so every
    link spent ~25 s solving the same JavaScript challenges again. Kept here, only the
    first task after a YouTube player update pays that cost."""
    configured = str(getattr(config, "YTDLP_CACHE_DIR", "") or "").strip()

    folder = Path(
        configured
        or os.path.join(str(getattr(config, "SESSION_DIR", ".") or "."), "yt_cache")
    ).expanduser().resolve()

    try:
        folder.mkdir(
            mode=0o700,
            parents=True,
            exist_ok=True,
        )

        probe = folder / f".write_test_{os.getpid()}"
        probe.write_text("ok")
        probe.unlink(missing_ok=True)

        return folder

    except OSError:
        fallback = ROOT / "yt_cache"

        fallback.mkdir(
            mode=0o700,
            exist_ok=True,
        )

        return fallback


def _player_cache_files():
    folder = cache_directory_path() / "challenge-solver"

    try:
        return [
            path
            for path in folder.iterdir()
            if path.is_file() and path.name.startswith("player")
        ]

    except OSError:
        return []


def prune_player_cache(keep=4):
    """yt-dlp never removes old preprocessed players; keep only the newest few."""
    files = []

    for path in _player_cache_files():
        with contextlib.suppress(OSError):
            files.append((path.stat().st_mtime, path))

    files.sort(reverse=True)

    for _, path in files[keep:]:
        with contextlib.suppress(OSError):
            path.unlink()


def enable_player_cache():
    """Switch on yt-dlp's own cache of the preprocessed YouTube player.

    The EJS challenge solver sends the whole player script (~2-3 MB) to Node and has it
    preprocessed on every run - that is the ~25 s "Solving JS challenges". yt-dlp can keep the
    preprocessed player in its cache directory and reuse it, but ships with this switched off
    (no clean-up of old players). It is switched on here and old players are pruned, so only
    the first link after a YouTube player update pays the full cost."""
    global PLAYER_CACHE

    if not getattr(config, "YTDLP_PLAYER_CACHE", True):
        return

    try:
        from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP

    except Exception:
        diagnostic("Preprocessed player cache unavailable in this yt-dlp version.")
        return

    if not hasattr(EJSBaseJCP, "_ENABLE_PREPROCESSED_PLAYER_CACHE"):
        diagnostic("Preprocessed player cache unavailable in this yt-dlp version.")
        return

    classes = [EJSBaseJCP]

    with contextlib.suppress(Exception):
        classes.extend(EJSBaseJCP.__subclasses__())

    for cls in classes:
        with contextlib.suppress(Exception):
            cls._ENABLE_PREPROCESSED_PLAYER_CACHE = True

    PLAYER_CACHE = True

    prune_player_cache()

    diagnostic(
        f"Preprocessed player cache enabled ({len(_player_cache_files())} cached player(s))."
    )


def disable_player_cache():
    """Back to yt-dlp's default after a solver failure, and drop the cached players."""
    global PLAYER_CACHE

    with contextlib.suppress(Exception):
        from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP

        classes = [EJSBaseJCP]

        with contextlib.suppress(Exception):
            classes.extend(EJSBaseJCP.__subclasses__())

        for cls in classes:
            with contextlib.suppress(Exception):
                cls._ENABLE_PREPROCESSED_PLAYER_CACHE = False

    for path in _player_cache_files():
        with contextlib.suppress(OSError):
            path.unlink()

    PLAYER_CACHE = False


def _challenge_failure(error):
    text = (
        full_error_text(error)
        + " "
        + " ".join(DIAGNOSTIC_WARNINGS[-10:])
    ).lower()

    return (
        ("challenge" in text or "solver" in text or "jsc" in text)
        and any(word in text for word in ("fail", "error", "unable", "invalid"))
    )


def get_options(clients=None, parallel=True, use_cookies=True, quick=False):
    cache_directory = cache_directory_path()

    retries = max(
        1,
        min(
            int(
                getattr(
                    config,
                    "YTDLP_RETRIES",
                    10,
                )
            ),
            50,
        ),
    )

    timeout = max(
        5,
        int(
            getattr(
                config,
                "YTDLP_SOCKET_TIMEOUT",
                30,
            )
        ),
    )

    connections = fragment_connections() if parallel else 1

    dashy = parallel and connections > 1

    options = {
        "quiet": True,
        "no_warnings": False,
        "logger": WorkerLogger(),

        "extractor_args": build_extractor_args(clients, dashy=dashy),

        "cachedir": str(cache_directory),

        "noplaylist": True,
        "ignoreerrors": False,

        "continuedl": True,
        "overwrites": False,
        "nopart": False,

        "retries": retries,
        "fragment_retries": retries,
        "extractor_retries": 1 if quick else min(3, retries),
        "file_access_retries": 3,
        "retry_sleep_functions": {
            "http": _backoff,
            "fragment": _backoff,
            "extractor": _backoff,
        },

        "socket_timeout": timeout,

        "concurrent_fragment_downloads": connections,

        "buffersize": 1024 * 1024,

        "skip_unavailable_fragments": False,

        "fixup": "detect_or_warn",

        "noprogress": True,
        "progress_hooks": [progress_hook],

        "restrictfilenames": True,

        "outtmpl": str(
            ROOT / "stream_%(format_id)s.%(ext)s"
        ),
    }

    if not dashy:
        options["http_chunk_size"] = chunk_size()

    diagnostic(
        f"Download connections per stream: {connections}"
        + (" (ranged DASH fragments)" if dashy else " (single connection, chunked)")
    )

    if COOKIE_FILE and use_cookies:
        options["cookiefile"] = str(COOKIE_FILE)

    if NODE_PATH:
        options["js_runtimes"] = {
            "node": {
                "path": NODE_PATH,
            },
        }

    if ACTIVE_PROXY:
        options["proxy"] = ACTIVE_PROXY

        diagnostic(
            "yt-dlp proxy is enabled."
        )

    user_agent = environment_value(
        "YTDLP_USER_AGENT"
    )

    if user_agent:
        options["http_headers"] = {
            "User-Agent": user_agent,
        }

        diagnostic(
            "Custom YouTube user agent is enabled."
        )

    source_address = environment_value(
        "YTDLP_SOURCE_ADDRESS"
    )

    if source_address:
        options["source_address"] = source_address

        diagnostic(
            "yt-dlp source address configured."
        )

    return options


def positive_number(value):
    try:
        number = float(value)

        if math.isfinite(number) and number > 0:
            return number

    except (TypeError, ValueError):
        pass

    return 0.0


def format_size(fmt):
    return int(
        positive_number(fmt.get("filesize"))
        or positive_number(
            fmt.get("filesize_approx")
        )
        or 0
    )


def estimated_size(fmt, duration=0):
    size = format_size(fmt)

    if size:
        return size

    bitrate = (
        positive_number(fmt.get("tbr"))
        or positive_number(fmt.get("vbr"))
        + positive_number(fmt.get("abr"))
    )

    duration = positive_number(duration)

    if bitrate and duration:
        return int(bitrate * 1000 / 8 * duration)

    return 0


def has_video(fmt):
    return (
        fmt.get("vcodec") not in (None, "none")
        and positive_number(fmt.get("width")) > 0
        and positive_number(fmt.get("height")) > 0
    )


def has_audio(fmt):
    return (
        fmt.get("acodec") not in (None, "none")
    )


def resolution(fmt):
    return min(
        int(
            positive_number(
                fmt.get("width")
            )
        ),
        int(
            positive_number(
                fmt.get("height")
            )
        ),
    )


def quality_height(fmt):
    """The quality YouTube names the stream by (2160p for 3840x2160, 1080p for a 1080x1920 Short)."""
    note = str(fmt.get("format_note") or "")

    match = re.search(
        r"(\d{3,4})[pP]",
        note,
    )

    if match:
        return int(match.group(1))

    return resolution(fmt)


def video_family(fmt):
    codec = (
        fmt.get("vcodec") or ""
    ).lower()

    if codec.startswith(("avc", "h264")):
        return "h264"

    if codec.startswith(("vp9", "vp09")):
        return "vp9"

    if codec.startswith(("av01", "av1")):
        return "av1"

    if codec.startswith(("hev", "hvc", "h265")):
        return "hevc"

    if codec.startswith("vp8"):
        return "vp8"

    return codec or "unknown"


def audio_codec(fmt):
    return (
        fmt.get("acodec") or ""
    ).lower()


def audio_bitrate(fmt):
    return positive_number(
        fmt.get("abr")
    ) or positive_number(
        fmt.get("tbr")
    )


def is_sdr(fmt):
    return str(
        fmt.get("dynamic_range") or "SDR"
    ).upper() == "SDR"


def video_rank(fmt):
    return (
        not has_audio(fmt),
        is_sdr(fmt),
        positive_number(fmt.get("fps")),
        positive_number(fmt.get("width"))
        * positive_number(fmt.get("height")),
        positive_number(fmt.get("vbr"))
        or positive_number(fmt.get("tbr")),
        positive_number(fmt.get("quality")),
    )


def audio_rank(fmt):
    return (
        fmt.get("language_preference") or 0,
        "drc" not in str(fmt.get("format_id") or "").lower(),
        positive_number(
            fmt.get("audio_channels")
        ),
        audio_bitrate(fmt),
        positive_number(fmt.get("asr")),
        not has_video(fmt),
    )


def usable_formats(formats):
    return [
        fmt
        for fmt in formats or []
        if fmt.get("url")
        and fmt.get("format_id") is not None
        and not fmt.get("has_drm")
        and fmt.get("protocol") != "mhtml"
        and (has_video(fmt) or has_audio(fmt))
    ]


def pick_video(videos):
    target = int(
        str(JOB.get("vq", "0") or "0")
        if str(JOB.get("vq", "0") or "0").isdigit()
        else 0
    )

    heights = sorted({
        quality_height(fmt)
        for fmt in videos
    })

    if target <= 0:
        chosen = heights[-1]

    else:
        below = [
            height
            for height in heights
            if height <= target
        ]

        chosen = below[-1] if below else heights[0]

        if chosen != target:
            diagnostic(
                f"{target}p is not offered, using {chosen}p."
            )

    candidates = [
        fmt
        for fmt in videos
        if quality_height(fmt) == chosen
    ]

    codec = JOB.get("vc", "auto")

    if codec in ("h264", "vp9", "av1"):
        preferred = [
            fmt
            for fmt in candidates
            if video_family(fmt) == codec
        ]

        if preferred:
            candidates = preferred

        else:
            diagnostic(
                f"No {codec} stream at {chosen}p, using the best other codec."
            )

    container = JOB.get("vf", "auto")

    if container == "webm":
        preferred = [
            fmt
            for fmt in candidates
            if video_family(fmt) in ("vp9", "av1", "vp8")
        ]

        if preferred:
            candidates = preferred

    elif container in ("mp4", "auto"):
        preferred = [
            fmt
            for fmt in candidates
            if video_family(fmt) in ("h264", "av1", "vp9", "hevc")
        ]

        if preferred:
            candidates = preferred

    return max(
        candidates,
        key=video_rank,
    )


def pick_audio(audios, video_mode):
    candidates = list(audios)

    requested = JOB.get("af", "auto")

    def prefer(test):
        nonlocal candidates

        matching = [
            fmt
            for fmt in candidates
            if test(audio_codec(fmt))
        ]

        if matching:
            candidates = matching

    if requested == "m4a":
        prefer(lambda codec: codec.startswith(("mp4a", "aac")))

    elif requested == "opus":
        prefer(lambda codec: codec.startswith("opus"))

    if video_mode:
        container = JOB.get("vf", "auto")

        if container == "webm":
            prefer(lambda codec: codec.startswith(("opus", "vorbis")))

        elif container in ("mp4", "auto"):
            prefer(lambda codec: codec.startswith(("mp4a", "aac", "opus", "mp3", "alac", "flac", "ac-3", "ec-3")))

            # Sent as a streamable Telegram video: AAC plays in every Telegram app.
            if JOB.get("stream_compat") and requested == "auto":
                prefer(lambda codec: codec.startswith(("mp4a", "aac")))

    # Original language track first (dubbed tracks rank lower).
    top_language = max(
        (fmt.get("language_preference") or 0)
        for fmt in candidates
    )

    candidates = [
        fmt
        for fmt in candidates
        if (fmt.get("language_preference") or 0) == top_language
    ]

    target = int(
        str(JOB.get("aq", "0") or "0")
        if str(JOB.get("aq", "0") or "0").isdigit()
        else 0
    )

    if (
        not video_mode
        and target > 0
        and requested != "mp3"
    ):
        enough = [
            fmt
            for fmt in candidates
            if audio_bitrate(fmt) >= target * 0.92
        ]

        if enough:
            return min(
                enough,
                key=lambda fmt: (
                    audio_bitrate(fmt),
                    "drc" in str(fmt.get("format_id") or "").lower(),
                ),
            )

    return max(
        candidates,
        key=audio_rank,
    )


def choose_formats(formats):
    usable = usable_formats(formats)

    videos = [
        fmt
        for fmt in usable
        if has_video(fmt)
    ]

    audios = [
        fmt
        for fmt in usable
        if has_audio(fmt)
    ]

    diagnostic(
        f"Formats detected: {len(formats or [])}. "
        f"Usable: {len(usable)}. "
        f"Video: {len(videos)}. "
        f"Audio: {len(audios)}."
    )

    if not usable:
        raise WorkerError(
            "YouTube returned no usable media formats."
        )

    if not audios:
        raise WorkerError(
            "No compatible audio stream was returned."
        )

    audio_only = [
        fmt
        for fmt in audios
        if not has_video(fmt)
    ]

    if JOB.get("mode") == "audio":
        return None, pick_audio(
            audio_only or audios,
            False,
        )

    if not videos:
        raise WorkerError(
            "No compatible video stream was returned. "
            "Highest detected resolution: 0p."
        )

    video = pick_video(videos)

    if has_audio(video) and not audio_only:
        return video, video

    audio = pick_audio(
        audio_only or audios,
        True,
    )

    return video, audio


def check_disk(required):
    if not getattr(
        config,
        "CHECK_DISK_SPACE",
        True,
    ):
        return

    free = shutil.disk_usage(
        ROOT
    ).free

    margin = int(
        getattr(
            config,
            "DISK_MARGIN_MB",
            300,
        )
    ) * MIB

    required = int(required) + margin

    if free < required:
        raise WorkerError(
            "Insufficient disk space. "
            f"Required: {required / GIB:.2f}GB. "
            f"Available: {free / GIB:.2f}GB."
        )


def progress_hook(data):
    global LAST_PROGRESS

    status = data.get("status")

    if status not in (
        "downloading",
        "finished",
    ):
        return

    info = data.get("info_dict") or {}

    key = str(
        info.get("format_id") or ""
    )

    if key not in STREAM_TOTALS:
        return

    downloaded = int(
        positive_number(
            data.get("downloaded_bytes")
        )
    )

    total = int(
        positive_number(
            data.get("total_bytes")
        )
        or positive_number(
            data.get("total_bytes_estimate")
        )
        or STREAM_TOTALS.get(key, 0)
    )

    if status == "finished":
        filename = data.get("filename")

        if filename:
            with contextlib.suppress(OSError):
                downloaded = Path(
                    filename
                ).stat().st_size

        downloaded = downloaded or total
        total = max(downloaded, total)

    STREAM_DONE[key] = downloaded
    STREAM_TOTALS[key] = max(
        downloaded,
        total,
    )

    now = time.monotonic()

    if (
        status == "downloading"
        and now - LAST_PROGRESS < 0.4
    ):
        return

    LAST_PROGRESS = now

    done = sum(
        STREAM_DONE.values()
    )

    known = all(
        value > 0
        for value in STREAM_TOTALS.values()
    )

    total_size = (
        sum(STREAM_TOTALS.values())
        if known
        else 0
    )

    emit(
        "progress",
        done=done,
        total=total_size,
        speed=positive_number(
            data.get("speed")
        ),
    )


def _finished_file(path):
    return (
        path.parent == ROOT
        and path.is_file()
        and path.stat().st_size > 0
        and not path.name.endswith(PARTIAL_SUFFIXES)
        and ".part-Frag" not in path.name
    )


def locate_downloads(info, selected, recorded):
    actual = {}

    for item in info.get(
        "requested_downloads"
    ) or []:
        key = str(
            item.get("format_id") or ""
        )

        value = (
            item.get("filepath")
            or item.get("_filename")
        )

        if not value:
            continue

        path = Path(
            value
        ).resolve()

        if key and _finished_file(path):
            actual[key] = path

    for key, value in recorded.items():
        path = Path(value).resolve()

        if _finished_file(path):
            actual.setdefault(
                key,
                path,
            )

    for fmt in selected:
        key = str(
            fmt["format_id"]
        )

        if key in actual:
            continue

        matches = [
            path
            for path in ROOT.glob(
                f"stream_{key}.*"
            )
            if _finished_file(path)
        ]

        if len(matches) == 1:
            actual[key] = matches[0]

        else:
            raise WorkerError(
                "yt-dlp did not produce the selected "
                f"media stream {key}."
            )

    return actual


def clean_partials():
    for path in ROOT.glob("stream_*"):
        with contextlib.suppress(OSError):
            if path.is_file():
                path.unlink()


def run_ffmpeg(arguments, stage="FFmpeg stream merging"):
    set_stage(stage)

    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *arguments,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    except FileNotFoundError:
        raise WorkerError(
            "FFmpeg is not installed."
        ) from None

    if result.returncode:
        detail = sanitize(
            result.stderr
        )

        warning(
            f"FFmpeg error: {detail}"
        )

        if "no space left" in detail.lower():
            raise WorkerError(
                "Insufficient disk space during merging."
            )

        raise WorkerError(
            "FFmpeg could not process the selected streams."
        )


def probe_file(path):
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )

        return json.loads(
            result.stdout or "{}"
        )

    except Exception:
        return None


def verify_output(path, expected_duration=0):
    if not path.is_file() or path.stat().st_size <= 0:
        raise WorkerError(
            "The final media file is missing or empty."
        )

    if not getattr(
        config,
        "VERIFY_DOWNLOAD",
        True,
    ):
        return

    data = probe_file(path)

    if data is None:
        raise WorkerError(
            "FFprobe could not validate the output."
        )

    streams = data.get("streams", [])

    if not any(
        stream.get("codec_type") == "audio"
        for stream in streams
    ):
        raise WorkerError(
            "The output contains no audio stream."
        )

    if JOB.get("mode") == "video":
        if not any(
            stream.get("codec_type") == "video"
            for stream in streams
        ):
            raise WorkerError(
                "The output contains no video stream."
            )

    expected = positive_number(expected_duration)

    actual = positive_number(
        (data.get("format") or {}).get("duration")
    )

    if expected >= 10 and actual:
        tolerance = max(5.0, expected * 0.03)

        if actual + tolerance < expected:
            raise WorkerError(
                "The downloaded file is incomplete "
                f"({int(actual)}s of {int(expected)}s). Please retry."
            )


def make_thumbnail(ydl, info):
    """YouTube thumbnail as a Telegram-ready JPEG (max 320 px, small), or None."""
    candidates = []

    for item in info.get("thumbnails") or []:
        url = item.get("url")

        if not url:
            continue

        width = positive_number(item.get("width"))

        candidates.append(
            (
                ".jpg" in url.lower(),
                0 < width <= 1280 or not width,
                float(item.get("preference") or 0),
                width,
                url,
            )
        )

    candidates.sort(reverse=True)

    urls = [entry[-1] for entry in candidates[:4]]

    if info.get("thumbnail") and info["thumbnail"] not in urls:
        urls.append(info["thumbnail"])

    source = ROOT / "thumb_source"
    output = ROOT / "thumb.jpg"

    for url in urls:
        try:
            with ydl.urlopen(url) as response:
                data = response.read(10 * MIB)

            if len(data) < 500:
                continue

            source.write_bytes(data)

            completed = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-vf",
                    "scale=320:320:force_original_aspect_ratio=decrease",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "4",
                    str(output),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )

            if (
                completed.returncode == 0
                and output.is_file()
                and 0 < output.stat().st_size <= 200 * 1024
            ):
                return output.name

        except Exception as exc:
            diagnostic(
                f"Thumbnail download failed: {type(exc).__name__}"
            )

        finally:
            with contextlib.suppress(OSError):
                source.unlink(missing_ok=True)

    with contextlib.suppress(OSError):
        output.unlink(missing_ok=True)

    return None


def live_filter(info, *, incomplete=False):
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return "live stream"

    return None


def _video_container(video, audio):
    family = video_family(video)
    codec = audio_codec(audio)

    mp4_ok = (
        family in ("h264", "av1", "vp9", "hevc")
        and codec.startswith(("mp4a", "aac", "opus", "mp3", "alac", "flac", "ac-3", "ec-3"))
    )

    webm_ok = (
        family in ("vp9", "av1", "vp8")
        and codec.startswith(("opus", "vorbis"))
    )

    requested = JOB.get("vf", "auto")

    if requested == "mkv":
        return "mkv"

    if requested == "webm":
        if webm_ok:
            return "webm"

        diagnostic("Streams do not fit WebM, using MKV.")
        return "mkv"

    if mp4_ok:
        return "mp4"

    if requested == "mp4":
        diagnostic("Streams do not fit MP4, using MKV.")

    return "mkv"


def _audio_output(audio, audio_path, info):
    codec = audio_codec(audio)

    requested = JOB.get("af", "auto")

    target = int(
        str(JOB.get("aq", "0") or "0")
        if str(JOB.get("aq", "0") or "0").isdigit()
        else 0
    )

    title = str(info.get("title") or "")[:300]
    artist = str(
        info.get("artist")
        or info.get("uploader")
        or info.get("channel")
        or ""
    )[:200]

    metadata = [
        "-metadata",
        f"title={title}",
        "-metadata",
        f"artist={artist}",
    ]

    base = [
        "-i",
        str(audio_path),
        "-map",
        "0:a:0",
        "-vn",
        "-map_metadata",
        "-1",
    ]

    if requested == "mp3":
        output = ROOT / "media.mp3"

        run_ffmpeg(
            [
                *base,
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{target or 320}k",
                *metadata,
                "-id3v2_version",
                "3",
                str(output),
            ],
            "MP3 conversion",
        )

        return output, f"MP3 {target or 320} kbps", True

    if requested == "m4a" and not codec.startswith(("mp4a", "aac")):
        output = ROOT / "media.m4a"

        run_ffmpeg(
            [
                *base,
                "-c:a",
                "aac",
                "-b:a",
                f"{target or 192}k",
                *metadata,
                "-movflags",
                "+faststart",
                str(output),
            ],
            "M4A conversion",
        )

        return output, f"AAC {target or 192} kbps", True

    if requested == "opus" and not codec.startswith("opus"):
        output = ROOT / "media.opus"

        run_ffmpeg(
            [
                *base,
                "-c:a",
                "libopus",
                "-b:a",
                f"{target or 160}k",
                *metadata,
                str(output),
            ],
            "Opus conversion",
        )

        return output, f"Opus {target or 160} kbps", True

    if codec.startswith("opus"):
        extension = "opus"
    elif codec.startswith(("mp4a", "aac")):
        extension = "m4a"
    else:
        extension = "mka"

    output = ROOT / f"media.{extension}"

    arguments = [
        *base,
        "-c:a",
        "copy",
        *metadata,
    ]

    if extension == "m4a":
        arguments.extend(["-movflags", "+faststart"])

    arguments.append(str(output))

    run_ffmpeg(arguments, "Audio extraction")

    bitrate = int(audio_bitrate(audio))

    label = codec.split(".")[0] or "audio"

    return output, (f"{label} {bitrate} kbps" if bitrate else label), False


def _video_output(video, audio, video_path, audio_path):
    extension = _video_container(video, audio)

    family = video_family(video)

    reencode = (
        getattr(config, "REENCODE_H264", False)
        and family != "h264"
        and resolution(video) <= int(getattr(config, "REENCODE_MAX_HEIGHT", 1080))
    )

    if reencode:
        extension = "mp4"

    output = ROOT / f"media.{extension}"

    if video_path == audio_path:
        arguments = [
            "-i",
            str(video_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
        ]

    else:
        arguments = [
            "-i",
            str(video_path),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
        ]

    if reencode:
        arguments.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                str(getattr(config, "FFMPEG_PRESET", "veryfast")),
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
            ]
        )

        threads = int(getattr(config, "FFMPEG_THREADS", 0) or 0)

        if not threads:
            threads = max(1, int(math.ceil(cpu_limit())))

        arguments.extend(["-threads", str(threads)])

        if audio_codec(audio).startswith(("mp4a", "aac")):
            arguments.extend(["-c:a", "copy"])
        else:
            arguments.extend(["-c:a", "aac", "-b:a", "192k"])

    else:
        arguments.extend(
            [
                "-c:v",
                "copy",
                "-c:a",
                "copy",
            ]
        )

    if extension == "mp4":
        arguments.extend(
            [
                "-movflags",
                "+faststart",
            ]
        )

    arguments.append(
        str(output)
    )

    run_ffmpeg(
        arguments,
        "H.264 re-encoding" if reencode else "FFmpeg stream merging",
    )

    height = quality_height(video)

    fps = int(positive_number(video.get("fps")))

    quality = (
        f"{height}p"
        + (str(fps) if fps > 30 else "")
        + f" ({video.get('width')}x{video.get('height')}) "
        + ("H.264 (re-encoded)" if reencode else (family.upper() if family != "unknown" else "Original"))
        + " + "
        + (audio_codec(audio).split(".")[0] or "audio")
    )

    if not is_sdr(video):
        quality += " HDR"

    return output, quality, reencode


class NotSerializable(Exception):
    pass


def _plain(value, path):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value

    if isinstance(value, dict):
        return {
            str(key): _plain(item, f"{path}.{key}")
            for key, item in value.items()
            if not str(key).startswith("__")
        }

    if isinstance(value, (list, tuple, set)) or (
        LazyList is not None and isinstance(value, LazyList)
    ):
        return [_plain(item, path + "[]") for item in value]

    raise NotSerializable(path)


def _plain_fragments(fmt):
    """Fragment list as plain JSON. yt-dlp builds "dashy" fragments lazily (a callable);
    those are rebuilt here as 10 MB range requests on the format URL, which is what they are."""
    fragments = fmt.get("fragments")

    if isinstance(fragments, (list, tuple)) or (
        LazyList is not None and isinstance(fragments, LazyList)
    ):
        return _plain(list(fragments), "fragments")

    url = fmt.get("url")
    size = int(positive_number(fmt.get("filesize")))

    if (fragments is not None and not callable(fragments)) or not url or not size:
        raise NotSerializable(f"format {fmt.get('format_id')}: fragments")

    return [
        {
            "url": update_url_query(
                url,
                {"range": f"{start}-{min(start + DASHY_FRAGMENT_SIZE, size) - 1}"},
            ),
        }
        for start in range(0, size, DASHY_FRAGMENT_SIZE)
    ]


def save_probe_info(info, clients, cookies, dashy, url):
    """Store the probe's raw extraction so the download can skip a second extraction.

    Returns the file name, or "" when the data cannot be stored safely (the download then
    extracts again, exactly as before)."""
    if not getattr(config, "YTDLP_INFO_REUSE_SECONDS", 1800):
        return ""

    try:
        formats = []

        for fmt in info.get("formats") or []:
            plain = _plain(
                {key: value for key, value in fmt.items() if key != "fragments"},
                f"format {fmt.get('format_id')}",
            )

            if fmt.get("fragments") is not None or (
                fmt.get("protocol") == "http_dash_segments"
                and not fmt.get("fragment_base_url")
            ):
                plain["fragments"] = _plain_fragments(fmt)

            formats.append(plain)

        stored = {}

        for key, value in info.items():
            if (
                key.startswith("__")
                or key in (
                    "formats",
                    "automatic_captions",
                    "requested_formats",
                    "requested_downloads",
                    "requested_subtitles",
                    "entries",
                )
            ):
                continue

            try:
                stored[key] = _plain(value, key)

            except NotSerializable:
                diagnostic(f"Probe data: field {key} not stored.")

        stored["formats"] = formats

        data = json.dumps(
            {
                "meta": {
                    "version": 1,
                    "created": time.time(),
                    "url": url,
                    "proxy": ACTIVE_PROXY,
                    "proxy_index": PROXY_INDEX,
                    "clients": list(clients),
                    "use_cookies": bool(cookies and COOKIE_FILE),
                    "dashy": bool(dashy),
                },
                "info": stored,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    except NotSerializable as exc:
        diagnostic(f"Probe data not reusable ({exc}); the download will extract again.")
        return ""

    except (TypeError, ValueError) as exc:
        diagnostic(f"Probe data not reusable ({type(exc).__name__}); the download will extract again.")
        return ""

    if len(data) > 24 * MIB:
        diagnostic("Probe data too large to store; the download will extract again.")
        return ""

    path = ROOT / PROBE_INFO_NAME

    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)

        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(data)

    except OSError as exc:
        diagnostic(f"Probe data could not be written ({type(exc).__name__}); the download will extract again.")
        return ""

    diagnostic(f"Probe data stored for the download ({len(data) // 1024} KB).")

    return PROBE_INFO_NAME


def _earliest_expiry(info):
    times = []

    for fmt in info.get("formats") or []:
        query = parse_qs(urlparse(str(fmt.get("url") or "")).query)

        value = (query.get("expire") or [""])[0]

        if value.isdigit():
            times.append(int(value))

    return min(times) if times else 0


def load_probe_info(url):
    """(info, meta) stored by the probe of this task when it can be reused safely, else None."""
    name = str(JOB.get("info_file") or "")

    if name != PROBE_INFO_NAME:
        return None

    path = ROOT / PROBE_INFO_NAME

    try:
        data = json.loads(path.read_text(encoding="utf-8"))

    except (OSError, ValueError):
        diagnostic("Stored probe data unreadable - extracting again.")
        return None

    finally:
        with contextlib.suppress(OSError):
            path.unlink()

    meta = data.get("meta") or {}
    info = data.get("info") or {}

    reason = None

    limit = int(getattr(config, "YTDLP_INFO_REUSE_SECONDS", 1800) or 0)

    age = time.time() - float(meta.get("created") or 0)

    proxies = proxy_list()
    index = meta.get("proxy_index")

    expiry = _earliest_expiry(info)

    if meta.get("version") != 1 or not info.get("formats"):
        reason = "unknown format"
    elif meta.get("url") != url:
        reason = "different link"
    elif limit <= 0 or age > limit or age < -60:
        reason = f"older than {limit} s"
    elif expiry and expiry - time.time() < 600:
        reason = "stream URLs about to expire"
    elif not isinstance(index, int) or not 0 <= index < len(proxies) or proxies[index] != meta.get("proxy"):
        reason = "proxy changed"
    elif meta.get("use_cookies") and not COOKIE_FILE:
        reason = "cookies changed"
    elif bool(meta.get("dashy")) != (fragment_connections() > 1):
        reason = "connection mode changed"

    if reason:
        diagnostic(f"Stored probe data not used ({reason}) - extracting again.")
        return None

    return info, meta


def download_from_probe(url):
    """Download straight from the probe's extraction: no second webpage / player / JS challenge.
    Returns the result, or None to fall back to a full extraction."""
    stored = load_probe_info(url)

    if not stored:
        return None

    info, meta = stored

    use_proxy(proxy_list(), meta["proxy_index"])

    clients = [str(item) for item in meta.get("clients") or []]
    cookies = bool(meta.get("use_cookies"))

    warnings_before = len(DIAGNOSTIC_WARNINGS)
    errors_before = len(DIAGNOSTIC_ERRORS)

    diagnostic("Reusing the probe's extraction - no second YouTube extraction.")

    try:
        result = _download_with_clients(
            url,
            clients,
            bool(meta.get("dashy")),
            cookies,
            preloaded=info,
        )

        result["proxy_index"] = PROXY_INDEX

        return result

    except Exception as exc:
        text = (
            full_error_text(exc)
            if isinstance(exc, DownloadError)
            else str(exc)
        )

        if isinstance(exc, WorkerError) and (
            _fatal_failure(text)
            or text.startswith("Skipped:")
        ):
            raise

        warning(
            "Reusing the probe's extraction failed "
            f"({sanitize(text, 200) or type(exc).__name__}) - extracting again."
        )

        # A rejected reuse (expired URLs, other exit IP) must not count as an IP block
        # or change the error shown for the full extraction.
        del DIAGNOSTIC_WARNINGS[warnings_before:]
        del DIAGNOSTIC_ERRORS[errors_before:]

        clean_partials()

        STREAM_TOTALS.clear()
        STREAM_DONE.clear()

        return None


def _download_with_clients(url, clients, parallel, cookies=True, preloaded=None):
    global LAST_PROGRESS

    selected = []
    recorded = {}

    choice = {
        "video": None,
        "audio": None,
    }

    def selector(context):
        formats = context.get("formats") or []

        video, audio = choose_formats(
            formats
        )

        choice["video"] = video
        choice["audio"] = audio

        unique = {}

        if video:
            unique[
                str(video["format_id"])
            ] = video

        unique[
            str(audio["format_id"])
        ] = audio

        selected.clear()
        selected.extend(
            unique.values()
        )

        STREAM_TOTALS.clear()
        STREAM_DONE.clear()

        duration = positive_number(
            JOB.get("duration")
        )

        for fmt in selected:
            key = str(
                fmt["format_id"]
            )

            STREAM_TOTALS[key] = format_size(fmt) or estimated_size(fmt, duration)
            STREAM_DONE[key] = 0

        estimated = sum(
            STREAM_TOTALS.values()
        )

        limit_mb = int(JOB.get("max_item_mb") or 0)

        if JOB.get("playlist_item") and limit_mb and estimated > limit_mb * MIB:
            raise WorkerError(
                f"Skipped: about {estimated / MIB:.0f}MB, above the "
                f"{limit_mb}MB playlist item limit."
            )

        check_disk(
            estimated * 2
        )

        diagnostic(
            "Selected native formats: "
            + ", ".join(unique.keys())
        )

        emit(
            "progress",
            done=0,
            total=estimated,
            speed=0,
        )

        set_stage("Media download")

        for fmt in selected:
            yield fmt

    def record_path(data):
        if data.get("status") != "finished":
            return

        info = data.get("info_dict") or {}

        key = str(
            info.get("format_id") or ""
        )

        filename = data.get("filename")

        if key and filename:
            recorded[key] = Path(
                filename
            ).resolve()

    options = get_options(clients, parallel, cookies)

    options.update(
        {
            "format": selector,
            "match_filter": live_filter,
            "progress_hooks": [
                progress_hook,
                record_path,
            ],
        }
    )

    set_stage("YouTube video extraction")

    diagnostic(
        "Starting YouTube extraction."
    )

    with yt_dlp.YoutubeDL(options) as ydl:
        if preloaded is not None:
            # Same processing yt-dlp runs after its own extraction, on the probe's result.
            info = ydl.process_ie_result(
                preloaded,
                download=True,
            )

        else:
            info = ydl.extract_info(
                url,
                download=True,
            )

        if info and live_filter(info):
            raise WorkerError(
                "This is a live stream or an upcoming premiere. "
                "It can be downloaded after it has ended."
            )

        thumbnail = None

        if info and selected:
            set_stage("Thumbnail")

            thumbnail = make_thumbnail(ydl, info)

    if not info:
        raise WorkerError(
            "YouTube returned no video information."
        )

    if not selected or not choice["audio"]:
        raise WorkerError(
            "YouTube returned no selected media streams."
        )

    paths = locate_downloads(
        info,
        selected,
        recorded,
    )

    audio = choice["audio"]
    audio_path = paths[
        str(audio["format_id"])
    ]

    title = str(
        info.get("title")
        or "YouTube"
    )

    duration = positive_number(info.get("duration"))

    width = height = 0

    if JOB.get("mode") == "audio":
        output, quality, converted = _audio_output(
            audio,
            audio_path,
            info,
        )

    else:
        video = choice["video"]

        if not video:
            raise WorkerError(
                "The selected video stream is missing."
            )

        video_path = paths[
            str(video["format_id"])
        ]

        output, quality, converted = _video_output(
            video,
            audio,
            video_path,
            audio_path,
        )

        width = int(positive_number(video.get("width")))
        height = int(positive_number(video.get("height")))

    set_stage("Output verification")

    verify_output(output, duration)

    total_size = sum(
        path.stat().st_size
        for path in set(paths.values())
        if path.exists()
    )

    emit(
        "progress",
        done=total_size,
        total=total_size,
        speed=0,
    )

    for path in set(paths.values()):
        if path != output:
            path.unlink(
                missing_ok=True
            )

    return {
        "filename": output.name,
        "title": title[:500],
        "quality": quality,
        "converted": bool(converted),
        "duration": int(duration),
        "width": width,
        "height": height,
        "uploader": str(
            info.get("artist")
            or info.get("uploader")
            or info.get("channel")
            or ""
        )[:200],
        "thumbnail": thumbnail or "",
        "webpage_url": str(info.get("webpage_url") or url)[:300],
    }


def _cookie_less_retry(cookies):
    """A cookie-less attempt failed while cookies exist: the cookie attempts decide, not this one."""
    return bool(COOKIE_FILE) and not cookies


def _download_any_client(url, parallel):
    """Download with the first proxy / client set that works (see client_candidates)."""
    failures = []

    proxies, order = proxy_order()

    for index in order:
        use_proxy(proxies, index)

        tracker = BlockTracker()

        for clients, cookies in client_candidates():
            label = candidate_label(clients, cookies)

            tracker.start()

            try:
                result = _download_with_clients(url, clients, parallel, cookies)

                result["proxy_index"] = PROXY_INDEX

                return result

            except DownloadError as exc:
                text = full_error_text(exc)

                if not _retryable_failure(text) and not _cookie_less_retry(cookies):
                    raise
                failures.append(f"{label}: {classify_error(exc)}")
                warning(f"Client set {label} got no usable formats, trying the next one.")

                if tracker.failed():
                    break

            except WorkerError as exc:
                if not _retryable_failure(str(exc)) and not _cookie_less_retry(cookies):
                    raise
                failures.append(f"{label}: {exc}")
                warning(f"Client set {label} got no usable formats, trying the next one.")

                if tracker.failed():
                    break

        if index != order[-1]:
            warning("Every client failed through this connection, trying the next proxy.")

    raise WorkerError(
        blocked_message(failures)
    )


def download_media(url):
    """Parallel ranged download first; on failure the old single-connection way.
    Network errors are retried DOWNLOAD_ATTEMPTS times (partial files are resumed)."""
    attempts = max(
        1,
        int(getattr(config, "DOWNLOAD_ATTEMPTS", 3)),
    )

    reused = download_from_probe(url)

    if reused is not None:
        return reused

    modes = [True, False] if fragment_connections() > 1 else [False]

    last_error = None

    for parallel in modes:
        for attempt in range(1, attempts + 1):
            try:
                return _download_any_client(url, parallel)

            except (DownloadError, WorkerError) as exc:
                text = (
                    full_error_text(exc)
                    if isinstance(exc, DownloadError)
                    else str(exc)
                )

                last_error = exc

                if _fatal_failure(text):
                    raise

                if isinstance(exc, WorkerError) and not _network_failure(text):
                    raise

                if _network_failure(text) and attempt < attempts:
                    delay = min(30, 3 * 2 ** (attempt - 1))

                    warning(
                        f"Network failure (attempt {attempt}/{attempts}), "
                        f"retrying in {delay}s."
                    )

                    time.sleep(delay)
                    continue

                break

        if parallel and len(modes) > 1:
            warning(
                "Parallel download failed, retrying once with a single connection."
            )

            clean_partials()

    if last_error is not None:
        raise last_error

    raise WorkerError("The download failed.")


def summarize_video(info, clients, url):
    formats = info.get("formats") or []

    usable = usable_formats(formats)

    duration = positive_number(info.get("duration"))

    videos = [
        fmt
        for fmt in usable
        if has_video(fmt)
    ]

    audio_only = [
        fmt
        for fmt in usable
        if has_audio(fmt)
        and not has_video(fmt)
    ]

    best_audio = (
        max(audio_only, key=audio_rank)
        if audio_only
        else None
    )

    audio_size = (
        estimated_size(best_audio, duration)
        if best_audio
        else 0
    )

    groups = {}

    for fmt in videos:
        groups.setdefault(
            quality_height(fmt),
            [],
        ).append(fmt)

    heights = []

    for height, candidates in groups.items():
        chosen = max(candidates, key=video_rank)

        size = estimated_size(chosen, duration)

        if not has_audio(chosen):
            size += audio_size

        heights.append(
            {
                "height": int(height),
                "fps": int(max(positive_number(fmt.get("fps")) for fmt in candidates)),
                "size": int(size),
                "hdr": any(not is_sdr(fmt) for fmt in candidates),
                "codecs": sorted({video_family(fmt) for fmt in candidates}),
            }
        )

    heights.sort(
        key=lambda item: item["height"],
        reverse=True,
    )

    width = int(positive_number(info.get("width")))
    height = int(positive_number(info.get("height")))

    if videos:
        top = max(videos, key=lambda fmt: (quality_height(fmt), video_rank(fmt)))
        width = int(positive_number(top.get("width"))) or width
        height = int(positive_number(top.get("height"))) or height

    short = (
        "/shorts/" in str(info.get("original_url") or url)
        or str(info.get("media_type") or "").lower() == "short"
        or (height > width > 0 and 0 < duration <= 180)
    )

    return {
        "kind": "video",
        "title": str(info.get("title") or "YouTube")[:500],
        "uploader": str(
            info.get("uploader")
            or info.get("channel")
            or ""
        )[:200],
        "duration": int(duration),
        "is_live": bool(live_filter(info)),
        "short": bool(short),
        "width": width,
        "height": height,
        "max_height": heights[0]["height"] if heights else 0,
        "heights": heights,
        "audio_size": int(audio_size),
        "audio_abr": int(audio_bitrate(best_audio)) if best_audio else 0,
        "clients": list(clients),
        "webpage_url": str(info.get("webpage_url") or url)[:300],
    }


def probe_media(url):
    """Formats of one video for the quality menu.

    yt-dlp's default client set is tried first; when it only returns a low-quality stream
    (the "single 360p" case) the next client sets are tried and the richest result is kept.
    When every client fails through one connection, the next proxy (YTDLP_PROXY list) is used.

    The probe uses exactly the extractor settings of the download (same clients, cookies,
    proxy, js runtime and "dashy" formats) and keeps yt-dlp's raw extraction, so the download
    can process that same result instead of extracting a second time."""
    best = None
    best_info = None
    best_cookies = False
    failures = []

    dashy = fragment_connections() > 1

    proxies, order = proxy_order()

    for index in order:
        use_proxy(proxies, index)

        tracker = BlockTracker()

        for clients, cookies in client_candidates():
            label = candidate_label(clients, cookies)

            tracker.start()

            options = get_options(clients, parallel=True, use_cookies=cookies, quick=True)

            options.update(
                {
                    "skip_download": True,
                    "ignore_no_formats_error": True,
                }
            )

            set_stage("YouTube format discovery")

            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    # process=False: the extractor's own result, before yt-dlp's format
                    # selection - exactly what the download would process.
                    info = ydl.extract_info(
                        url,
                        download=False,
                        process=False,
                    )

                    hops = 0

                    while (
                        info
                        and info.get("_type") in ("url", "url_transparent")
                        and info.get("url")
                        and hops < 3
                    ):
                        hops += 1

                        info = ydl.extract_info(
                            info["url"],
                            download=False,
                            process=False,
                            ie_key=info.get("ie_key"),
                        )

            except DownloadError as exc:
                text = full_error_text(exc)

                if not _retryable_failure(text) and not _cookie_less_retry(cookies):
                    raise

                failures.append(f"{label}: {classify_error(exc)}")
                warning(f"Client set {label} returned no formats, trying the next one.")

                if tracker.failed():
                    break

                continue

            if not info:
                if tracker.failed():
                    break

                continue

            summary = summarize_video(info, clients, url)

            summary["use_cookies"] = bool(cookies and COOKIE_FILE)
            summary["proxy_index"] = PROXY_INDEX

            if summary["is_live"]:
                return summary

            if not summary["heights"] and not summary["audio_size"] and not usable_formats(info.get("formats")):
                failures.append(f"{label}: no usable formats")
                warning(f"Client set {label} returned no formats, trying the next one.")

                if tracker.failed():
                    break

                continue

            if best is None or summary["max_height"] > best["max_height"]:
                best = summary
                best_info = info
                best_cookies = cookies

            if best["max_height"] > 360:
                break

        if best is not None:
            break

        if index != order[-1]:
            warning("Every client failed through this connection, trying the next proxy.")

    if best is None:
        raise WorkerError(
            blocked_message(failures)
        )

    diagnostic(
        "Qualities offered: "
        + ", ".join(f"{item['height']}p" for item in best["heights"])
        + f" (client: {candidate_label(best['clients'], best['use_cookies'])})"
    )

    use_proxy(proxies, best["proxy_index"])

    best["info_file"] = save_probe_info(
        best_info,
        best["clients"],
        best_cookies,
        dashy,
        url,
    )

    return best


def playlist_entries(url):
    options = get_options(parallel=False)

    limit = int(
        getattr(
            config,
            "MAX_PLAYLIST_ITEMS",
            0,
        ) or 0
    )

    options.update(
        {
            "extract_flat": "in_playlist",
            "skip_download": True,
            "noplaylist": False,
            "lazy_playlist": False,
        }
    )

    if limit > 0:
        options["playlistend"] = limit

    set_stage("YouTube playlist extraction")

    proxies, order = proxy_order()

    info = None

    for index in order:
        use_proxy(proxies, index)

        if ACTIVE_PROXY:
            options["proxy"] = ACTIVE_PROXY

        else:
            options.pop("proxy", None)

        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(
                    url,
                    download=False,
                )

            break

        except DownloadError as exc:
            text = full_error_text(exc).lower()

            if index == order[-1] or not (
                "429" in text
                or "403" in text
                or _network_failure(text)
            ):
                raise

            warning("Playlist extraction failed through this connection, trying the next proxy.")

    if not info:
        raise WorkerError(
            "YouTube returned no playlist information."
        )

    entries = []
    seen = set()

    def collect(items, depth=0):
        for entry in items or []:
            if not entry:
                continue

            if entry.get("_type") == "playlist" and depth < 2:
                collect(entry.get("entries"), depth + 1)
                continue

            video_id = str(entry.get("id") or "")

            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                match = re.search(
                    r"(?:v=|/shorts/|youtu\.be/|/live/)([A-Za-z0-9_-]{11})",
                    str(entry.get("url") or ""),
                )

                video_id = match.group(1) if match else ""

            if not video_id or video_id in seen:
                continue

            if entry.get("live_status") in ("is_live", "is_upcoming"):
                continue

            seen.add(video_id)

            entries.append(
                "https://www.youtube.com/watch?v="
                + video_id
            )

            if limit > 0 and len(entries) >= limit:
                return

    collect(info.get("entries"))

    if not entries:
        raise WorkerError(
            "The playlist contains no accessible videos."
        )

    total = int(
        positive_number(info.get("playlist_count"))
        or len(entries)
    )

    return {
        "entries": entries,
        "title": str(
            info.get("title")
            or info.get("playlist_title")
            or "YouTube playlist"
        )[:300],
        "uploader": str(
            info.get("uploader")
            or info.get("channel")
            or ""
        )[:200],
        "total": max(total, len(entries)),
    }


def main():
    global JOB
    global ROOT
    global COOKIE_FILE

    try:
        line = sys.stdin.readline()

        if not line:
            raise WorkerError(
                "No worker configuration was received."
            )

        JOB = json.loads(line)

        ROOT = Path(
            JOB["folder"]
        ).expanduser().resolve()

        if not ROOT.is_dir():
            raise WorkerError(
                "The task directory does not exist."
            )

        verify_dependencies()

        enable_player_cache()

        COOKIE_FILE = prepare_cookies()

        proxies = proxy_list()

        use_proxy(proxies, proxy_order()[1][0])

        if not ACTIVE_PROXY:
            diagnostic("No YTDLP_PROXY configured - connecting to YouTube directly.")

        operation = JOB.get(
            "operation"
        )

        handlers = {
            "playlist": playlist_entries,
            "probe": probe_media,
            "download": download_media,
        }

        if operation not in handlers:
            raise WorkerError(
                "Unknown worker operation."
            )

        try:
            result = handlers[operation](
                JOB["url"]
            )

        except Exception as exc:
            if not (PLAYER_CACHE and _challenge_failure(exc)):
                raise

            # The cached preprocessed player was rejected: drop it and run once more with
            # yt-dlp's default behaviour.
            warning(
                "JS challenge solving failed with the cached player - "
                "clearing the player cache and retrying once."
            )

            disable_player_cache()

            if operation == "download":
                clean_partials()

                STREAM_TOTALS.clear()
                STREAM_DONE.clear()

            JOB.pop("info_file", None)

            result = handlers[operation](
                JOB["url"]
            )

        emit(
            "result",
            **result,
        )

        return 0

    except Exception as exc:
        diagnostic(
            f"Failure stage: {STAGE}"
        )

        for detail in exception_details(exc):
            warning(
                f"Original exception: {detail}"
            )

        emit(
            "error",
            error_type=type(exc).__name__,
            message=classify_error(exc),
        )

        return 1

    finally:
        if COOKIE_FILE:
            with contextlib.suppress(OSError):
                COOKIE_FILE.unlink(
                    missing_ok=True
                )

        if ROOT:
            with contextlib.suppress(OSError):
                (
                    ROOT / "youtube.cookies.txt"
                ).unlink(
                    missing_ok=True
                )

            with contextlib.suppress(OSError):
                shutil.rmtree(
                    ROOT / "yt_cache",
                    ignore_errors=True,
                )


if __name__ == "__main__":
    raise SystemExit(main())
