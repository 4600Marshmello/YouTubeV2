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


# ============================================================
# CONSTANTS
# ============================================================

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

MAX_DIAGNOSTICS = 15


# ============================================================
# EXCEPTIONS
# ============================================================

class WorkerError(Exception):
    """A safe, user-facing worker error."""


# ============================================================
# WORKER COMMUNICATION
# ============================================================

def emit(event, **values):
    payload = {
        "event": event,
        **values,
    }

    print(
        json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ),
        flush=True,
    )


def diagnostic(message):
    emit(
        "diagnostic",
        message=sanitize(message),
    )


def warning(message):
    emit(
        "warning",
        message=sanitize(message),
    )


def set_stage(stage):
    global STAGE

    STAGE = stage

    diagnostic(
        f"Stage: {stage}"
    )


# ============================================================
# SAFE DIAGNOSTIC LOGGING
# ============================================================

def sanitize(value, limit=1000):
    """
    Remove common sensitive values from diagnostics.

    Never intentionally print raw cookies, HTTP headers,
    proxy credentials, signed media URLs or environment values.
    """

    text = str(value or "")

    # Remove ANSI terminal formatting.
    text = re.sub(
        r"\x1b\[[0-9;]*[A-Za-z]",
        "",
        text,
    )

    # Redact sensitive HTTP headers.
    text = re.sub(
        r"(?im)^\s*"
        r"(?:cookie|set-cookie|authorization|proxy-authorization)"
        r"\s*[:=].*$",
        "[sensitive header removed]",
        text,
    )

    # Avoid logging tab-separated cookie records.
    text = "\n".join(
        "[cookie record removed]"
        if line.count("\t") >= 5
        else line
        for line in text.splitlines()
    )

    # Remove URLs, including signed googlevideo URLs.
    text = re.sub(
        r"(?i)\b(?:https?|socks4a?|socks5h?)://[^\s<>\"']+",
        "[URL removed]",
        text,
    )

    # Remove common token and cookie assignments.
    text = re.sub(
        r"(?i)\b("
        r"SID|HSID|SSID|APISID|SAPISID|"
        r"LOGIN_INFO|"
        r"__Secure-[A-Za-z0-9_-]+|"
        r"authorization|cookie|"
        r"access_token|refresh_token|"
        r"po_token|pot|signature|sig|"
        r"password|passwd|token"
        r")\s*=\s*[^&\s;,]+",
        r"\1=[REDACTED]",
        text,
    )

    # Remove unusually long opaque values.
    text = re.sub(
        r"[A-Za-z0-9_-]{80,}",
        "[opaque value removed]",
        text,
    )

    # Remove known local paths.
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


def remember(collection, message):
    message = sanitize(message)

    if not message:
        return

    if message not in collection:
        collection.append(message)

    if len(collection) > MAX_DIAGNOSTICS:
        del collection[0]


class WorkerLogger:
    """
    yt-dlp logger that preserves useful extraction errors
    without forwarding raw debug traffic.
    """

    def debug(self, message):
        text = str(message or "").strip()

        if text.startswith("[debug]"):
            return

        lower = text.lower()

        allowed = (
            "downloading webpage",
            "downloading player",
            "downloading api json",
            "downloading player api json",
            "downloading m3u8 information",
            "downloading initial data",
            "extracting url",
            "extracting information",
            "solving js challenges",
            "downloading javascript",
            "downloading client config",
        )

        if any(marker in lower for marker in allowed):
            diagnostic(text)

    def info(self, message):
        self.debug(message)

    def warning(self, message):
        message = sanitize(message)

        if not message:
            return

        if message not in DIAGNOSTIC_WARNINGS:
            warning(
                f"yt-dlp warning: {message}"
            )

        remember(
            DIAGNOSTIC_WARNINGS,
            message,
        )

    def error(self, message):
        message = sanitize(message)

        if not message:
            return

        if message not in DIAGNOSTIC_ERRORS:
            warning(
                f"yt-dlp error: {message}"
            )

        remember(
            DIAGNOSTIC_ERRORS,
            message,
        )


# ============================================================
# EXCEPTION INSPECTION
# ============================================================

def exception_details(error):
    """
    Extract the original exception from yt-dlp DownloadError,
    including its exc_info, cause and context.
    """

    pending = [error]

    visited = set()

    details = []

    while pending and len(visited) < 15:
        current = pending.pop(0)

        if not isinstance(current, BaseException):
            continue

        identity = id(current)

        if identity in visited:
            continue

        visited.add(identity)

        description = sanitize(
            str(current),
            limit=900,
        )

        if description:
            entry = (
                f"{type(current).__name__}: "
                f"{description}"
            )

            if entry not in details:
                details.append(entry)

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

    return details


def error_text(error):
    details = exception_details(error)

    details.extend(
        DIAGNOSTIC_ERRORS[-4:]
    )

    return " | ".join(details)


def is_transient(error):
    text = error_text(error).lower()

    permanent = (
        "http error 403",
        "http error 429",
        "sign in to confirm",
        "not a bot",
        "private video",
        "video unavailable",
        "members-only",
        "no space left",
        "cookies are no longer valid",
        "requested format",
        "invalid cookie",
        "age-restricted",
        "geo restricted",
        "not available in your country",
    )

    if any(item in text for item in permanent):
        return False

    temporary = (
        "timed out",
        "timeout",
        "connection reset",
        "connection aborted",
        "connection refused",
        "temporary failure",
        "remote end closed",
        "remote disconnected",
        "network is unreachable",
        "http error 500",
        "http error 502",
        "http error 503",
        "http error 504",
        "incomplete read",
        "incompleteread",
        "content too short",
        "name resolution",
    )

    return any(
        item in text
        for item in temporary
    )


def classify_error(error):
    if isinstance(error, WorkerError):
        return str(error)

    details = error_text(error)

    text = details.lower()

    warnings = " ".join(
        DIAGNOSTIC_WARNINGS[-5:]
    ).lower()

    if "no space left" in text or "errno 28" in text:
        return (
            "Insufficient server disk space. "
            "Free storage and retry."
        )

    if "permission denied" in text:
        return (
            "The download directory or cookie file "
            "is not accessible."
        )

    if (
        "cookies are no longer valid" in text
        or "cookies have expired" in text
        or "cookies have been rotated" in text
        or "cookies are no longer valid" in warnings
    ):
        return (
            "YouTube rejected the saved cookies. "
            "Upload a fresh signed-in cookies.txt "
            "through /botsettings."
        )

    if (
        "sign in to confirm" in text
        or "not a bot" in text
        or "login required" in text
        or "authentication required" in text
    ):
        return (
            "YouTube rejected the authenticated session. "
            "Check the uploaded cookies and account access."
        )

    if "private video" in text:
        return (
            "This video is private or the configured "
            "YouTube account does not have access."
        )

    if (
        "members-only" in text
        or "members only" in text
        or "join this channel" in text
    ):
        return (
            "The configured YouTube account does not "
            "have access to this members-only video."
        )

    if (
        "age-restricted" in text
        or "confirm your age" in text
    ):
        return (
            "YouTube requires an eligible authenticated "
            "account to access this video."
        )

    if (
        "http error 403" in text
        or "403 forbidden" in text
    ):
        return (
            "YouTube refused access (HTTP 403). "
            "Check the authenticated session, media access "
            "and yt-dlp installation."
        )

    if (
        "http error 429" in text
        or "too many requests" in text
    ):
        return (
            "YouTube rate-limited the server (HTTP 429). "
            "Wait before retrying."
        )

    if "http error 404" in text:
        return (
            "YouTube returned HTTP 404. "
            "The requested resource was not found."
        )

    if (
        "http error 500" in text
        or "http error 502" in text
        or "http error 503" in text
        or "http error 504" in text
    ):
        return (
            "YouTube returned a temporary server error. "
            "Retry later."
        )

    if (
        "ssl" in text
        or "certificate verify failed" in text
    ):
        return (
            "The server could not establish a verified "
            "HTTPS connection to YouTube."
        )

    if (
        "name resolution" in text
        or "getaddrinfo" in text
        or "name or service not known" in text
    ):
        return (
            "The hosting server could not resolve "
            "YouTube's network address."
        )

    if (
        "timed out" in text
        or "timeout" in text
        or "connection reset" in text
        or "connection refused" in text
        or "network is unreachable" in text
    ):
        return (
            "The network connection to YouTube failed "
            "after retrying."
        )

    if (
        "javascript" in text
        or "challenge solving" in text
        or "signature extraction" in text
        or "nsig extraction" in text
    ):
        return (
            "YouTube JavaScript processing failed. "
            "Check Node.js, yt-dlp and yt-dlp-ejs."
        )

    if (
        "requested format" in text
        or "no video formats" in text
        or "only images" in text
        or "no formats" in text
    ):
        if (
            "challenge" in warnings
            or "javascript" in warnings
            or "signature" in warnings
        ):
            return (
                "No usable streams were returned after "
                "JavaScript challenge processing."
            )

        if "po token" in warnings:
            return (
                "YouTube requires additional media "
                "authorization for the available streams."
            )

        return (
            "YouTube returned no usable media formats. "
            "Try Original / MKV and Best available."
        )

    if (
        "video unavailable" in text
        or "video has been removed" in text
        or "not available in your country" in text
    ):
        return (
            "The requested video is unavailable "
            "to the configured account or server."
        )

    if "unsupported url" in text:
        return "The supplied YouTube URL is unsupported."

    if (
        "failed to extract" in text
        or "unable to extract" in text
    ):
        return (
            "yt-dlp could not extract YouTube video information. "
            "Check the detailed Render diagnostics."
        )

    if "ffmpeg" in text:
        return (
            "FFmpeg could not process the selected streams."
        )

    if "cookie" in text:
        return (
            "The YouTube cookie file could not be loaded. "
            "Upload a valid Netscape cookies.txt file."
        )

    # Keep the actual diagnostics in Render, not in Telegram.
    return (
        f"{STAGE} failed ({type(error).__name__}). "
        "The original sanitized error is available "
        "in the Render logs."
    )


# ============================================================
# DEPENDENCY VALIDATION
# ============================================================

def dependency_version(package):
    try:
        return version(package)

    except PackageNotFoundError:
        raise WorkerError(
            f"Required dependency {package} is not installed. "
            "Rebuild the Docker image."
        ) from None


def verify_dependencies():
    global NODE_PATH

    set_stage("Dependency verification")

    downloader_version = dependency_version(
        "yt-dlp"
    )

    ejs_version = dependency_version(
        "yt-dlp-ejs"
    )

    diagnostic(
        f"yt-dlp version: {downloader_version}"
    )

    diagnostic(
        f"yt-dlp-ejs version: {ejs_version}"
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

    for executable in ("ffmpeg", "ffprobe"):
        if not shutil.which(executable):
            raise WorkerError(
                f"{executable} is missing from the server."
            )

    diagnostic(
        "FFmpeg and FFprobe available."
    )


# ============================================================
# COOKIE MANAGEMENT
# ============================================================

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
        size = source.stat().st_size

        if size == 0:
            raise WorkerError(
                "The uploaded YouTube cookie file is empty."
            )

        if size > 10 * MIB:
            raise WorkerError(
                "The YouTube cookie file exceeds 10 MiB."
            )

        raw = source.read_bytes()

    except OSError:
        raise WorkerError(
            "Unable to read the configured YouTube cookies."
        ) from None

    try:
        content = raw.decode("utf-8-sig")

    except UnicodeDecodeError:
        raise WorkerError(
            "The YouTube cookie file must be UTF-8 text."
        ) from None

    # Only normalize line endings and a leading BOM.
    # Do not reconstruct cookie entries, domains or attributes.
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
            "Invalid cookie format. "
            "Use a Netscape cookies.txt export, not JSON."
        )

    if "\x00" in content:
        raise WorkerError(
            "The uploaded cookie file contains invalid data."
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
            "Unable to create an isolated cookie copy."
        ) from None

    try:
        jar = YoutubeDLCookieJar(
            str(destination)
        )

        jar.load()

    except Exception as exc:
        diagnostic(
            "Cookie parser error type: "
            + type(exc).__name__
        )

        raise WorkerError(
            "yt-dlp could not parse the Netscape cookie file. "
            "Upload a fresh export."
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
            "All YouTube cookies have expired. "
            "Upload fresh cookies through /botsettings."
        )

    session_names = {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Secure-1PAPISID",
        "__Secure-3PAPISID",
        "LOGIN_INFO",
    }

    authenticated = any(
        cookie.name in session_names
        for cookie in valid
    )

    if not authenticated:
        raise WorkerError(
            "No signed-in YouTube session cookies were detected. "
            "Upload cookies from your signed-in account."
        )

    diagnostic(
        "YouTube cookie file validated. "
        f"Entries: {len(youtube_cookies)}. "
        f"Non-expired: {len(valid)}."
    )

    diagnostic(
        "Isolated cookie copy prepared. "
        "Server authentication has not yet been verified."
    )

    return destination


# ============================================================
# YT-DLP OPTIONS
# ============================================================

def retry_delay(attempt):
    return min(
        20,
        2 ** min(int(attempt), 4),
    )


def get_options():
    cache_directory = ROOT / "yt_cache"

    cache_directory.mkdir(
        mode=0o700,
        exist_ok=True,
    )

    retries = max(
        1,
        min(
            int(config.YTDLP_RETRIES),
            10,
        ),
    )

    timeout = max(
        15,
        int(config.YTDLP_SOCKET_TIMEOUT),
    )

    fragments = max(
        1,
        min(
            int(
                config.YTDLP_CONCURRENT_FRAGMENTS
                or 2
            ),
            8,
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

        "cachedir": str(cache_directory),

        "noplaylist": True,
        "ignoreerrors": False,

        "continuedl": True,
        "overwrites": False,
        "nopart": False,

        "retries": retries,
        "fragment_retries": retries,
        "extractor_retries": 3,
        "file_access_retries": 3,

        "retry_sleep_functions": {
            "http": retry_delay,
            "fragment": retry_delay,
            "extractor": retry_delay,
        },

        "socket_timeout": timeout,

        "concurrent_fragment_downloads": fragments,

        "skip_unavailable_fragments": False,

        "fixup": "detect_or_warn",

        "noprogress": True,
        "progress_hooks": [progress_hook],

        "restrictfilenames": True,

        "outtmpl": str(
            ROOT / "stream_%(format_id)s.%(ext)s"
        ),
    }

    chunk_size = int(
        getattr(
            config,
            "YTDLP_CHUNK_SIZE_MB",
            0,
        )
    )

    if chunk_size > 0:
        options["http_chunk_size"] = (
            chunk_size * MIB
        )

    return options


# ============================================================
# MEDIA FORMAT UTILITIES
# ============================================================

def positive_number(value):
    try:
        value = float(value)

        if math.isfinite(value) and value > 0:
            return value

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
        and positive_number(
            fmt.get("width")
        ) > 0
        and positive_number(
            fmt.get("height")
        ) > 0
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
    bitrate = positive_number(
        fmt.get("abr")
    )

    if not bitrate and not has_video(fmt):
        bitrate = positive_number(
            fmt.get("tbr")
        )

    return bitrate


def video_rank(fmt):
    hdr_rank = {
        "DV": 5,
        "HDR12": 4,
        "HDR10+": 3,
        "HDR10": 2,
        "HLG": 1,
    }

    return (
        resolution(fmt),

        positive_number(fmt.get("width"))
        * positive_number(fmt.get("height")),

        positive_number(fmt.get("fps")),

        hdr_rank.get(
            fmt.get("dynamic_range"),
            0,
        ),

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

        positive_number(
            fmt.get("asr")
        ),

        not has_video(fmt),
    )


def compatible_video(fmt):
    codec = (
        fmt.get("vcodec") or ""
    ).lower()

    container = JOB["vf"]

    if container == "webm":
        if not codec.startswith(
            (
                "vp8",
                "vp9",
                "vp09",
                "av01",
                "av1",
            )
        ):
            return False

    if container == "mp4":
        if not codec.startswith(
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

    minimum = int(JOB["vq"])

    return resolution(fmt) >= minimum


def compatible_audio(fmt):
    codec = (
        fmt.get("acodec") or ""
    ).lower()

    requested = JOB["af"]

    if requested == "m4a":
        if not codec.startswith(
            ("mp4a", "aac")
        ):
            return False

    if requested == "opus":
        if not codec.startswith("opus"):
            return False

    if JOB["mode"] == "video":
        container = JOB["vf"]

        if container == "webm":
            if not codec.startswith(
                ("opus", "vorbis")
            ):
                return False

        if container == "mp4":
            if not codec.startswith(
                (
                    "mp4a",
                    "aac",
                    "opus",
                    "alac",
                )
            ):
                return False

    minimum = int(JOB["aq"])

    if minimum and audio_bitrate(fmt) < minimum:
        return False

    return True


def choose_formats(formats):
    usable = [
        fmt
        for fmt in formats
        if fmt.get("url")
        and fmt.get("format_id") is not None
        and not fmt.get("has_drm")
        and fmt.get("protocol") != "mhtml"
    ]

    all_videos = [
        fmt
        for fmt in usable
        if has_video(fmt)
    ]

    all_audios = [
        fmt
        for fmt in usable
        if has_audio(fmt)
    ]

    diagnostic(
        f"Formats detected: {len(formats)}. "
        f"Usable: {len(usable)}. "
        f"Video: {len(all_videos)}. "
        f"Audio: {len(all_audios)}."
    )

    if not usable:
        raise WorkerError(
            "YouTube returned no usable media formats. "
            "Check the extraction warnings in Render."
        )

    audio_candidates = [
        fmt
        for fmt in all_audios
        if compatible_audio(fmt)
    ]

    if not audio_candidates:
        highest_audio = max(
            (
                audio_bitrate(fmt)
                for fmt in all_audios
            ),
            default=0,
        )

        raise WorkerError(
            "No audio stream matches the requested "
            "codec and minimum bitrate. "
            f"Highest detected bitrate: "
            f"{highest_audio:.0f} kbps."
        )

    audio_only = [
        fmt
        for fmt in audio_candidates
        if not has_video(fmt)
    ]

    if JOB["mode"] == "audio":
        audio = max(
            audio_only or audio_candidates,
            key=audio_rank,
        )

        return None, audio

    videos = [
        fmt
        for fmt in all_videos
        if compatible_video(fmt)
    ]

    if not videos:
        highest = max(
            (
                resolution(fmt)
                for fmt in all_videos
            ),
            default=0,
        )

        raise WorkerError(
            "No video matches the requested resolution "
            "and output container. "
            f"Highest detected resolution: {highest}p."
        )

    video = max(
        videos,
        key=video_rank,
    )

    if audio_only:
        audio = max(
            audio_only,
            key=audio_rank,
        )

    elif (
        has_audio(video)
        and compatible_audio(video)
    ):
        audio = video

    else:
        audio = max(
            audio_candidates,
            key=audio_rank,
        )

    return video, audio


# ============================================================
# DISK SPACE
# ============================================================

def check_disk(required):
    if not config.CHECK_DISK_SPACE:
        return

    free = shutil.disk_usage(
        ROOT
    ).free

    margin = (
        config.DISK_MARGIN_MB * MIB
    )

    required = int(required) + margin

    diagnostic(
        f"Disk available: {free / GIB:.2f}GB. "
        f"Estimated required: {required / GIB:.2f}GB."
    )

    if free < required:
        raise WorkerError(
            "Insufficient disk space. "
            f"Required: {required / GIB:.2f}GB. "
            f"Available: {free / GIB:.2f}GB."
        )


# ============================================================
# DOWNLOAD PROGRESS
# ============================================================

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
            try:
                downloaded = Path(
                    filename
                ).stat().st_size

            except OSError:
                pass

        downloaded = downloaded or total

        if downloaded:
            total = downloaded

        diagnostic(
            f"Format {key} download finished. "
            f"Size: {downloaded / MIB:.2f}MB."
        )

    STREAM_DONE[key] = downloaded

    STREAM_TOTALS[key] = max(
        downloaded,
        total,
    )

    now = time.monotonic()

    if (
        status != "finished"
        and now - LAST_PROGRESS < 0.4
    ):
        return

    LAST_PROGRESS = now

    processed = sum(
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
        done=processed,
        total=total_size,
        speed=positive_number(
            data.get("speed")
        ),
    )


# ============================================================
# PLAYLIST PROCESSING
# ============================================================

def playlist_entries(url):
    set_stage("Playlist extraction")

    options = get_options()

    options.update({
        "extract_flat": "in_playlist",
        "skip_download": True,
        "noplaylist": False,
        "playlistend": max(
            1,
            config.MAX_PLAYLIST_ITEMS,
        ),
    })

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

        if not re.fullmatch(
            r"[A-Za-z0-9_-]{11}",
            video_id,
        ):
            continue

        entries.append(
            "https://www.youtube.com/watch?v="
            + video_id
        )

    if not entries:
        raise WorkerError(
            "The playlist contains no accessible videos."
        )

    diagnostic(
        f"Playlist entries found: {len(entries)}."
    )

    return entries


# ============================================================
# ACTUAL OUTPUT FILE DETECTION
# ============================================================

def valid_download_path(value):
    if not value:
        return None

    try:
        path = Path(value).resolve()

        if path.parent != ROOT:
            return None

        if not path.is_file():
            return None

        if path.stat().st_size <= 0:
            return None

        if path.name.endswith(
            (
                ".part",
                ".tmp",
                ".ytdl",
                ".temp",
            )
        ):
            return None

        return path

    except OSError:
        return None


def locate_downloads(
    info,
    selected,
    recorded,
):
    actual = {}

    for entry in info.get(
        "requested_downloads"
    ) or []:
        key = str(
            entry.get("format_id") or ""
        )

        path = valid_download_path(
            entry.get("filepath")
            or entry.get("_filename")
        )

        if key and path:
            actual[key] = path

    for key, original_path in recorded.items():
        path = valid_download_path(
            original_path
        )

        if path:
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

        candidates = []

        for candidate in ROOT.glob(
            "stream_*"
        ):
            if not candidate.name.startswith(
                f"stream_{key}."
            ):
                continue

            path = valid_download_path(
                candidate
            )

            if path:
                candidates.append(path)

        if len(candidates) == 1:
            actual[key] = candidates[0]

        else:
            raise WorkerError(
                "yt-dlp did not produce a complete "
                f"output file for format {key}."
            )

    return actual


# ============================================================
# FFMPEG PROCESSING
# ============================================================

def run_ffmpeg(arguments):
    set_stage("FFmpeg stream merging")

    try:
        process = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel", "error",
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
            "FFmpeg is missing from the server."
        ) from None

    if process.returncode == 0:
        diagnostic(
            "FFmpeg stream copy completed."
        )

        return

    detail = sanitize(
        process.stderr,
        limit=800,
    )

    warning(
        f"FFmpeg error: {detail}"
    )

    text = detail.lower()

    if "no space left" in text:
        raise WorkerError(
            "Insufficient disk space during FFmpeg merging."
        )

    if (
        "invalid data" in text
        or "end of file" in text
    ):
        raise WorkerError(
            "A downloaded media stream is incomplete or invalid."
        )

    raise WorkerError(
        "FFmpeg could not preserve the original streams "
        "in the selected container. "
        "Choose Original / MKV."
    )


def verify_output(path):
    set_stage("Output verification")

    if (
        not path.is_file()
        or path.stat().st_size <= 0
    ):
        raise WorkerError(
            "The final media file is missing or empty."
        )

    if not config.VERIFY_DOWNLOAD:
        diagnostic(
            "FFprobe verification disabled by configuration."
        )

        return

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height:"
                "format=size,duration",
                "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
        )

        metadata = json.loads(
            result.stdout
        )

    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
    ) as exc:
        diagnostic(
            "FFprobe error type: "
            + type(exc).__name__
        )

        raise WorkerError(
            "FFprobe could not validate the downloaded media."
        ) from None

    streams = metadata.get(
        "streams"
    ) or []

    audio_streams = [
        stream
        for stream in streams
        if stream.get("codec_type") == "audio"
    ]

    video_streams = [
        stream
        for stream in streams
        if stream.get("codec_type") == "video"
    ]

    if not audio_streams:
        raise WorkerError(
            "The final output contains no audio stream."
        )

    if JOB["mode"] == "video":
        if not video_streams:
            raise WorkerError(
                "The final output contains no video stream."
            )

        actual = max(
            min(
                stream.get("width") or 0,
                stream.get("height") or 0,
            )
            for stream in video_streams
        )

        if actual < int(JOB["vq"]):
            raise WorkerError(
                "The output resolution is below "
                "the requested minimum."
            )

        diagnostic(
            f"Verified resolution: {actual}p."
        )

    diagnostic(
        "Output verification successful. "
        f"Size: {path.stat().st_size / MIB:.2f}MB."
    )


# ============================================================
# MEDIA DOWNLOAD
# ============================================================

def download_media(url):
    global LAST_PROGRESS

    selected = []
    recorded = {}

    choice = {
        "video": None,
        "audio": None,
    }

    def selector(context):
        set_stage("Format selection")

        formats = context.get(
            "formats"
        ) or []

        video, audio = choose_formats(
            formats
        )

        choice["video"] = video
        choice["audio"] = audio

        unique_formats = {}

        if video:
            unique_formats[
                str(video["format_id"])
            ] = video

        unique_formats[
            str(audio["format_id"])
        ] = audio

        selected.clear()

        selected.extend(
            unique_formats.values()
        )

        STREAM_TOTALS.clear()
        STREAM_DONE.clear()

        for fmt in selected:
            key = str(
                fmt["format_id"]
            )

            STREAM_TOTALS[key] = format_size(
                fmt
            )

            STREAM_DONE[key] = 0

        estimated = sum(
            STREAM_TOTALS.values()
        )

        check_disk(
            estimated * 2
        )

        if video:
            diagnostic(
                "Selected video: "
                f"{video.get('format_id')} | "
                f"{video.get('width')}x"
                f"{video.get('height')} | "
                f"{video.get('vcodec')}."
            )

        diagnostic(
            "Selected audio: "
            f"{audio.get('format_id')} | "
            f"{audio.get('acodec')} | "
            f"{audio_bitrate(audio):.0f} kbps."
        )

        diagnostic(
            "Selected native formats: "
            + ", ".join(
                unique_formats.keys()
            )
        )

        if all(
            STREAM_TOTALS.values()
        ):
            emit(
                "progress",
                done=0,
                total=estimated,
                speed=0,
            )

        set_stage("Media download")

        # Yield individual native streams.
        # yt-dlp handles each actual download.
        # FFmpeg merges them afterward without transcoding.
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

        if filename and key:
            recorded[key] = Path(
                filename
            ).resolve()

    def reject_live(info, *, incomplete=False):
        if info.get("is_live"):
            raise WorkerError(
                "Active livestreams are not supported."
            )

        return None

    options = get_options()

    options.update({
        "format": selector,

        "progress_hooks": [
            progress_hook,
            record_path,
        ],

        "match_filter": reject_live,
    })

    LAST_PROGRESS = 0.0

    set_stage(
        "YouTube video extraction"
    )

    diagnostic(
        "Starting authenticated yt-dlp extraction."
    )

    with yt_dlp.YoutubeDL(options) as ydl:
        # Accessing cookiejar forces yt-dlp to load the
        # task-specific cookie file before extraction.
        jar = ydl.cookiejar

        diagnostic(
            f"yt-dlp loaded {len(jar)} cookie entries."
        )

        info = ydl.extract_info(
            url,
            download=True,
        )

    if not info:
        raise WorkerError(
            "YouTube returned no downloadable video information."
        )

    if info.get("is_live"):
        raise WorkerError(
            "Active livestreams are not supported."
        )

    if not selected or not choice["audio"]:
        raise WorkerError(
            "The extractor returned no selected media streams."
        )

    set_stage(
        "Downloaded file detection"
    )

    paths = locate_downloads(
        info,
        selected,
        recorded,
    )

    video = choice["video"]
    audio = choice["audio"]

    audio_path = paths[
        str(audio["format_id"])
    ]

    title = str(
        info.get("title")
        or "YouTube"
    )

    downloaded_size = sum(
        path.stat().st_size
        for path in set(paths.values())
    )

    diagnostic(
        "Native streams downloaded. "
        f"Combined size: {downloaded_size / MIB:.2f}MB."
    )

    check_disk(downloaded_size)

    if JOB["mode"] == "audio":
        codec = (
            audio.get("acodec") or ""
        ).lower()

        if codec.startswith("opus"):
            extension = "opus"

        elif codec.startswith(
            ("mp4a", "aac")
        ):
            extension = "m4a"

        else:
            extension = "mka"

        output = ROOT / (
            f"media.{extension}"
        )

        run_ffmpeg([
            "-i", str(audio_path),
            "-map", "0:a:0",
            "-vn",
            "-c:a", "copy",
            str(output),
        ])

        bitrate = audio_bitrate(
            audio
        )

        quality = (
            f"{codec} • {bitrate:.0f} kbps"
            if bitrate
            else codec
        )

    else:
        if not video:
            raise WorkerError(
                "The selected video stream is missing."
            )

        video_path = paths[
            str(video["format_id"])
        ]

        extension = (
            "mkv"
            if JOB["vf"] == "auto"
            else JOB["vf"]
        )

        if extension not in (
            "mkv",
            "mp4",
            "webm",
        ):
            raise WorkerError(
                "Unsupported output video container."
            )

        output = ROOT / (
            f"media.{extension}"
        )

        if video_path == audio_path:
            arguments = [
                "-i", str(video_path),
                "-map", "0:v:0",
                "-map", "0:a:0",
            ]

        else:
            arguments = [
                "-i", str(video_path),
                "-i", str(audio_path),
                "-map", "0:v:0",
                "-map", "1:a:0",
            ]

        arguments.extend([
            "-c:v", "copy",
            "-c:a", "copy",
        ])

        if extension == "mp4":
            arguments.extend([
                "-movflags", "+faststart",
            ])

        arguments.append(
            str(output)
        )

        run_ffmpeg(
            arguments
        )

        quality = (
            f"{video.get('width')}×"
            f"{video.get('height')} • "
            f"{video.get('fps') or '?'} FPS • "
            f"{video.get('vcodec') or 'Original'}"
        )

    verify_output(
        output
    )

    emit(
        "progress",
        done=downloaded_size,
        total=downloaded_size,
        speed=0,
    )

    for path in set(paths.values()):
        if path != output:
            path.unlink(
                missing_ok=True
            )

    diagnostic(
        "Download and native stream processing completed."
    )

    return {
        "filename": output.name,
        "title": title[:500],
        "quality": quality,
    }


# ============================================================
# TRANSIENT ERROR RETRIES
# ============================================================

def execute_with_retries(operation, url):
    attempts = max(
        1,
        min(
            int(
                getattr(
                    config,
                    "DOWNLOAD_ATTEMPTS",
                    2,
                )
            ),
            3,
        ),
    )

    for attempt in range(
        1,
        attempts + 1,
    ):
        DIAGNOSTIC_ERRORS.clear()
        DIAGNOSTIC_WARNINGS.clear()

        diagnostic(
            f"Processing attempt {attempt}/{attempts}."
        )

        try:
            if operation == "playlist":
                return {
                    "entries": playlist_entries(
                        url
                    )
                }

            if operation == "download":
                return download_media(
                    url
                )

            raise WorkerError(
                "Unknown worker operation."
            )

        except WorkerError:
            raise

        except (
            DownloadError,
            OSError,
            TimeoutError,
        ) as exc:
            for detail in exception_details(exc):
                warning(
                    f"{STAGE}: {detail}"
                )

            if (
                attempt >= attempts
                or not is_transient(exc)
            ):
                raise

            wait = min(
                15,
                2 ** attempt,
            )

            diagnostic(
                "Temporary network failure. "
                f"Retrying in {wait} seconds."
            )

            time.sleep(wait)

    raise WorkerError(
        "The download attempts were exhausted."
    )


# ============================================================
# WORKER ENTRY POINT
# ============================================================

def main():
    global JOB
    global ROOT
    global COOKIE_FILE

    try:
        raw_input = sys.stdin.readline()

        if not raw_input:
            raise WorkerError(
                "The worker received no task configuration."
            )

        JOB = json.loads(
            raw_input
        )

        ROOT = Path(
            JOB["folder"]
        ).expanduser().resolve()

        if not ROOT.is_dir():
            raise WorkerError(
                "The task download directory is missing."
            )

        operation = JOB.get(
            "operation"
        )

        if operation not in (
            "download",
            "playlist",
        ):
            raise WorkerError(
                "Invalid download operation."
            )

        if JOB.get("mode") not in (
            "video",
            "audio",
        ):
            raise WorkerError(
                "Invalid download mode."
            )

        if JOB.get("vf") not in (
            "auto",
            "mkv",
            "mp4",
            "webm",
        ):
            raise WorkerError(
                "Invalid video container."
            )

        if JOB.get("af") not in (
            "auto",
            "m4a",
            "opus",
        ):
            raise WorkerError(
                "Invalid audio format."
            )

        if not isinstance(
            JOB.get("url"),
            str,
        ):
            raise WorkerError(
                "Missing YouTube URL."
            )

        verify_dependencies()

        COOKIE_FILE = prepare_cookies()

        result = execute_with_retries(
            operation,
            JOB["url"],
        )

        emit(
            "result",
            **result,
        )

        return 0

    except Exception as exc:
        diagnostic(
            f"Failure stage: {STAGE}."
        )

        diagnostic(
            "Exception type: "
            + type(exc).__name__
        )

        details = exception_details(
            exc
        )

        for detail in details:
            warning(
                f"Original exception: {detail}"
            )

        for detail in DIAGNOSTIC_ERRORS[-4:]:
            warning(
                f"Final yt-dlp diagnostic: {detail}"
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
