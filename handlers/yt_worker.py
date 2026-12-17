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

import yt_dlp

from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.utils import DownloadError


from services import variables as config


MIB = 1024 * 1024
GIB = 1024 * MIB

JOB = {}
ROOT = None
COOKIE_FILE = None
NODE_PATH = None

STAGE = "Initialization"
LAST_PROGRESS = 0.0

STREAM_TOTALS = {}
STREAM_DONE = {}

DIAGNOSTIC_ERRORS = []
DIAGNOSTIC_WARNINGS = []

MAX_DIAGNOSTICS = 20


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
            "Check the proxy and Render network access."
        )

    if "ffmpeg" in text:
        return "FFmpeg could not process the selected streams."

    return (
        f"{STAGE} failed ({type(error).__name__}). "
        "Check the Render diagnostic log."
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

    diagnostic(
        "yt-dlp-ejs version: "
        + dependency_version("yt-dlp-ejs")
    )

    NODE_PATH = shutil.which("node")

    if not NODE_PATH:
        raise WorkerError(
            "Node.js is missing from the server."
        )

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

    except (
        OSError,
        subprocess.SubprocessError,
    ):
        raise WorkerError(
            "Node.js could not be executed."
        ) from None

    node_version = result.stdout.strip()

    match = re.search(
        r"v?(\d+)\.",
        node_version,
    )

    if not match or int(match.group(1)) < 22:
        raise WorkerError(
            "Node.js 22 or newer is required."
        )

    diagnostic(
        f"Node.js version: {node_version}"
    )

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
    set_stage("Cookie validation")

    source = Path(
        JOB["cookie_source"]
    ).expanduser().resolve()

    destination = ROOT / "youtube.cookies.txt"

    if not source.is_file():
        raise WorkerError(
            "YouTube cookies are missing. "
            "Upload cookies.txt through /botsettings."
        )

    try:
        content = source.read_text(
            encoding="utf-8-sig"
        )

        if not content.strip():
            raise WorkerError(
                "The YouTube cookie file is empty."
            )

    except UnicodeDecodeError:
        raise WorkerError(
            "The YouTube cookie file must be UTF-8 text."
        ) from None

    except OSError:
        raise WorkerError(
            "The YouTube cookie file cannot be read."
        ) from None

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
        raise WorkerError(
            "Invalid cookie format. Use Netscape cookies.txt."
        )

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
        raise WorkerError(
            "Unable to create the isolated cookie copy."
        ) from None

    try:
        jar = YoutubeDLCookieJar(
            str(destination)
        )

        jar.load()

    except Exception:
        raise WorkerError(
            "yt-dlp could not parse the cookie file."
        ) from None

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

    if not youtube_cookies:
        raise WorkerError(
            "No YouTube-domain cookies were found."
        )

    valid = [
        cookie
        for cookie in youtube_cookies
        if cookie.value
        and not cookie.is_expired()
    ]

    if not valid:
        raise WorkerError(
            "All YouTube cookies have expired."
        )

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


def _configured_clients():
    """Player clients set in the environment (YTDLP_PLAYER_CLIENT, or YT_PLAYER_CLIENTS
    from services/variables.py - both names are read, comma separated)."""
    raw = (
        environment_value("YTDLP_PLAYER_CLIENT")
        or environment_value("YT_PLAYER_CLIENTS")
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
    "sign in to confirm",
    "not a bot",
    "login required",
)


def _retryable_failure(text):
    text = (text or "").lower()
    return any(marker in text for marker in _RETRYABLE_MARKERS)


def client_candidates():
    """Player-client sets tried in order until one returns usable formats.

    A single fixed client fails with "no usable player formats" whenever YouTube
    decides that client needs a PO token, so several sets are tried before giving up."""
    order = []

    configured = _configured_clients()

    if configured:
        order.append(configured)

    if environment_value("YTDLP_PO_TOKEN"):
        # A configured PO token is bound to one client (mweb.gvs by default): try that one early.
        token_client = (
            environment_value("YTDLP_PO_TOKEN_TYPE") or "mweb.gvs"
        ).split(".")[0]
        order.append([token_client])

    # yt-dlp's own defaults first, then clients that usually work without a PO token.
    order.extend([[], ["tv_embedded"], ["web_safari"], ["mweb"]])

    unique = []

    for clients in order:
        if clients not in unique:
            unique.append(clients)

    return unique


def build_extractor_args(clients=None):
    # clients=None (playlist extraction) keeps the old behaviour: use whatever is configured.
    if clients is None:
        clients = _configured_clients()

    youtube = {}

    if clients:
        youtube["player_client"] = list(clients)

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
    else:
        diagnostic("No YouTube PO token configured.")

    diagnostic(
        "YouTube player clients: "
        + (", ".join(clients) if clients else "yt-dlp default")
    )

    return {"youtube": youtube} if youtube else {}


def get_options(clients=None):
    cache_directory = ROOT / "yt_cache"

    cache_directory.mkdir(
        mode=0o700,
        exist_ok=True,
    )

    retries = max(
        1,
        min(
            int(
                getattr(
                    config,
                    "YTDLP_RETRIES",
                    3,
                )
            ),
            4,
        ),
    )

    timeout = max(
        15,
        int(
            getattr(
                config,
                "YTDLP_SOCKET_TIMEOUT",
                45,
            )
        ),
    )

    options = {
        "quiet": True,
        "no_warnings": False,
        "logger": WorkerLogger(),

        "cookiefile": str(COOKIE_FILE),

        "js_runtimes": {
            "node": {
                "path": NODE_PATH,
            },
        },

        "extractor_args": build_extractor_args(clients),

        "cachedir": str(cache_directory),

        "noplaylist": True,
        "ignoreerrors": False,

        "continuedl": True,
        "overwrites": False,
        "nopart": False,

        "retries": retries,
        "fragment_retries": retries,
        "extractor_retries": 1,
        "file_access_retries": 2,

        "socket_timeout": timeout,

        "concurrent_fragment_downloads": max(
            1,
            min(
                int(
                    getattr(
                        config,
                        "YTDLP_CONCURRENT_FRAGMENTS",
                        2,
                    )
                ),
                4,
            ),
        ),

        "skip_unavailable_fragments": False,

        "fixup": "detect_or_warn",

        "noprogress": True,
        "progress_hooks": [progress_hook],

        "restrictfilenames": True,

        "outtmpl": str(
            ROOT / "stream_%(format_id)s.%(ext)s"
        ),
    }

    proxy = environment_value(
        "YTDLP_PROXY"
    )

    if proxy:
        options["proxy"] = proxy

        diagnostic(
            "yt-dlp proxy is enabled."
        )

    else:
        warning(
            "YTDLP_PROXY is not configured. "
            "Render's datacenter IP may receive HTTP 429."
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


def audio_bitrate(fmt):
    return positive_number(
        fmt.get("abr")
    ) or positive_number(
        fmt.get("tbr")
    )


def video_rank(fmt):
    return (
        resolution(fmt),
        positive_number(fmt.get("width"))
        * positive_number(fmt.get("height")),
        positive_number(fmt.get("fps")),
        positive_number(fmt.get("quality")),
        positive_number(fmt.get("vbr"))
        or positive_number(fmt.get("tbr")),
        not has_audio(fmt),
    )


def audio_rank(fmt):
    return (
        fmt.get("language_preference") or 0,
        positive_number(
            fmt.get("audio_channels")
        ),
        audio_bitrate(fmt),
        positive_number(fmt.get("asr")),
        not has_video(fmt),
    )


def compatible_video(fmt):
    codec = (
        fmt.get("vcodec") or ""
    ).lower()

    container = JOB.get("vf", "auto")

    if container == "webm" and not codec.startswith(
        (
            "vp8",
            "vp9",
            "vp09",
            "av01",
            "av1",
        )
    ):
        return False

    if container == "mp4" and not codec.startswith(
        (
            "avc",
            "h264",
            "av01",
            "av1",
            "vp9",
            "vp09",
            "hevc",
            "hev1",
            "hvc1",
        )
    ):
        return False

    minimum = int(
        JOB.get("vq", "0")
    )

    return resolution(fmt) >= minimum


def compatible_audio(fmt):
    codec = (
        fmt.get("acodec") or ""
    ).lower()

    requested = JOB.get(
        "af",
        "auto",
    )

    if requested == "m4a" and not codec.startswith(
        ("mp4a", "aac")
    ):
        return False

    if requested == "opus" and not codec.startswith(
        "opus"
    ):
        return False

    container = JOB.get(
        "vf",
        "auto",
    )

    if JOB.get("mode") == "video":
        if container == "webm" and not codec.startswith(
            ("opus", "vorbis")
        ):
            return False

        if container == "mp4" and not codec.startswith(
            (
                "mp4a",
                "aac",
                "opus",
                "alac",
            )
        ):
            return False

    minimum = int(
        JOB.get("aq", "0")
    )

    return audio_bitrate(fmt) >= minimum


def choose_formats(formats):
    usable = [
        fmt
        for fmt in formats
        if fmt.get("url")
        and fmt.get("format_id") is not None
        and not fmt.get("has_drm")
        and fmt.get("protocol") != "mhtml"
    ]

    videos = [
        fmt
        for fmt in usable
        if has_video(fmt)
        and compatible_video(fmt)
    ]

    audios = [
        fmt
        for fmt in usable
        if has_audio(fmt)
        and compatible_audio(fmt)
    ]

    diagnostic(
        f"Formats detected: {len(formats)}. "
        f"Usable: {len(usable)}. "
        f"Compatible video: {len(videos)}. "
        f"Compatible audio: {len(audios)}."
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
        return None, max(
            audio_only or audios,
            key=audio_rank,
        )

    if not videos:
        highest = max(
            (
                resolution(fmt)
                for fmt in usable
                if has_video(fmt)
            ),
            default=0,
        )

        raise WorkerError(
            "No compatible video stream was returned. "
            f"Highest detected resolution: {highest}p."
        )

    video = max(
        videos,
        key=video_rank,
    )

    audio = max(
        audio_only or audios,
        key=audio_rank,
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

        if (
            key
            and path.parent == ROOT
            and path.is_file()
            and path.stat().st_size > 0
            and not path.name.endswith(
                (
                    ".part",
                    ".ytdl",
                    ".tmp",
                )
            )
        ):
            actual[key] = path

    for key, value in recorded.items():
        path = Path(value).resolve()

        if (
            path.parent == ROOT
            and path.is_file()
            and path.stat().st_size > 0
        ):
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
            if path.is_file()
            and path.stat().st_size > 0
            and not path.name.endswith(
                (
                    ".part",
                    ".ytdl",
                    ".tmp",
                )
            )
        ]

        if len(matches) == 1:
            actual[key] = matches[0]

        else:
            raise WorkerError(
                "yt-dlp did not produce the selected "
                f"media stream {key}."
            )

    return actual


def run_ffmpeg(arguments):
    set_stage("FFmpeg stream merging")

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
            "FFmpeg could not merge the selected streams."
        )


def verify_output(path):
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

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
        )

        streams = json.loads(
            result.stdout
        ).get("streams", [])

    except Exception:
        raise WorkerError(
            "FFprobe could not validate the output."
        ) from None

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


def _download_with_clients(url, clients):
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

        for fmt in selected:
            key = str(
                fmt["format_id"]
            )

            STREAM_TOTALS[key] = format_size(fmt)
            STREAM_DONE[key] = 0

        estimated = sum(
            STREAM_TOTALS.values()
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

    options = get_options(clients)

    options.update(
        {
            "format": selector,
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
        diagnostic(
            f"yt-dlp loaded {len(ydl.cookiejar)} cookie entries."
        )

        try:
            info = ydl.extract_info(
                url,
                download=True,
            )

        except DownloadError as exc:
            raise exc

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

    if JOB.get("mode") == "audio":
        codec = (
            audio.get("acodec")
            or ""
        ).lower()

        extension = (
            "opus"
            if codec.startswith("opus")
            else (
                "m4a"
                if codec.startswith(
                    ("mp4a", "aac")
                )
                else "mka"
            )
        )

        output = ROOT / (
            f"media.{extension}"
        )

        run_ffmpeg(
            [
                "-i",
                str(audio_path),
                "-map",
                "0:a:0",
                "-vn",
                "-c:a",
                "copy",
                str(output),
            ]
        )

        quality = codec

    else:
        video = choice["video"]

        if not video:
            raise WorkerError(
                "The selected video stream is missing."
            )

        video_path = paths[
            str(video["format_id"])
        ]

        extension = (
            "mkv"
            if JOB.get("vf") == "auto"
            else JOB.get("vf")
        )

        if extension not in (
            "mkv",
            "mp4",
            "webm",
        ):
            extension = "mkv"

        output = ROOT / (
            f"media.{extension}"
        )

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

        run_ffmpeg(arguments)

        quality = (
            f"{video.get('width')}x"
            f"{video.get('height')} "
            f"{video.get('vcodec') or 'Original'}"
        )

    verify_output(output)

    total_size = sum(
        path.stat().st_size
        for path in set(paths.values())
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
    }


def download_media(url):
    """Download with the first client set that works (see client_candidates)."""
    failures = []

    for clients in client_candidates():
        label = ",".join(clients) if clients else "yt-dlp default"

        try:
            return _download_with_clients(url, clients)

        except DownloadError as exc:
            if not _retryable_failure(full_error_text(exc)):
                raise
            failures.append(f"{label}: {classify_error(exc)}")
            warning(f"Client set {label} got no usable formats, trying the next one.")

        except WorkerError as exc:
            if not _retryable_failure(str(exc)):
                raise
            failures.append(f"{label}: {exc}")
            warning(f"Client set {label} got no usable formats, trying the next one.")

    raise WorkerError(
        "YouTube returned no usable player formats with any client set ("
        + " | ".join(failures)
        + "). This commonly occurs when the server IP is blocked or a PO token is required."
    )


def playlist_entries(url):
    options = get_options()

    options.update(
        {
            "extract_flat": "in_playlist",
            "skip_download": True,
            "noplaylist": False,
            "playlistend": max(
                1,
                int(
                    getattr(
                        config,
                        "MAX_PLAYLIST_ITEMS",
                        15,
                    )
                ),
            ),
        }
    )

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(
            url,
            download=False,
        )

    if not info:
        raise WorkerError(
            "YouTube returned no playlist information."
        )

    entries = []

    for entry in info.get("entries") or []:
        if not entry:
            continue

        video_id = entry.get("id") or ""

        if re.fullmatch(
            r"[A-Za-z0-9_-]{11}",
            video_id,
        ):
            entries.append(
                "https://www.youtube.com/watch?v="
                + video_id
            )

    if not entries:
        raise WorkerError(
            "The playlist contains no accessible videos."
        )

    return {
        "entries": entries,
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

        COOKIE_FILE = prepare_cookies()

        operation = JOB.get(
            "operation"
        )

        if operation == "playlist":
            result = playlist_entries(
                JOB["url"]
            )

        elif operation == "download":
            result = download_media(
                JOB["url"]
            )

        else:
            raise WorkerError(
                "Unknown worker operation."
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
