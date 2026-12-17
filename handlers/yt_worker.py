from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

from pathlib import Path

import yt_dlp

from yt_dlp.cookies import YoutubeDLCookieJar

from services import variables as config


MIB = 1024 * 1024

JOB = {}
ROOT = None
COOKIE_FILE = None

LAST_PROGRESS = 0.0

STREAM_TOTALS = {}
STREAM_DONE = {}
STREAM_FINISHED = set()

LAST_WARNING = ""


class WorkerError(Exception):
    """A safe error that can be displayed to the requesting user."""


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
        ),
        flush=True,
    )


def positive_number(value):
    try:
        value = float(value)

        if math.isfinite(value) and value > 0:
            return value

    except (TypeError, ValueError):
        pass

    return 0.0


def classify_error(error):
    if isinstance(error, WorkerError):
        return str(error)

    text = str(error).lower()

    if "no space left" in text or "errno 28" in text:
        return "Insufficient disk space."

    if "permission denied" in text:
        return "The download directory is not writable."

    if (
        "cookies are no longer valid" in text
        or "cookies have expired" in text
        or "cookies have been rotated" in text
    ):
        return (
            "YouTube cookies have expired or been rotated. "
            "Upload fresh cookies through /botsettings."
        )

    if (
        "sign in to confirm" in text
        or "not a bot" in text
        or "login required" in text
        or "authentication required" in text
    ):
        return (
            "YouTube rejected the current authenticated session. "
            "Check the uploaded cookies."
        )

    if "private video" in text:
        return (
            "This video is private or the configured "
            "YouTube account does not have access."
        )

    if "members-only" in text or "members only" in text:
        return "The configured account cannot access this video."

    if "age-restricted" in text or "confirm your age" in text:
        return "YouTube requires an eligible authenticated account."

    if "http error 403" in text or "403 forbidden" in text:
        return (
            "YouTube refused media access (HTTP 403). "
            "Check the session and downloader dependencies."
        )

    if "http error 429" in text or "too many requests" in text:
        return (
            "YouTube rate-limited the server (HTTP 429). "
            "Wait before trying again."
        )

    if (
        "javascript" in text
        or "challenge solving" in text
        or "signature extraction" in text
        or "nsig extraction" in text
    ):
        return (
            "YouTube JavaScript processing failed. "
            "Check Node.js and yt-dlp-ejs."
        )

    if (
        "requested format" in text
        or "no video formats" in text
        or "only images" in text
    ):
        if LAST_WARNING:
            return LAST_WARNING

        return "No usable YouTube media formats were returned."

    if (
        "video unavailable" in text
        or "video has been removed" in text
        or "not available in your country" in text
    ):
        return "This video is unavailable to the configured account."

    if (
        "timed out" in text
        or "connection reset" in text
        or "connection refused" in text
        or "temporary failure" in text
        or "remote end closed" in text
    ):
        return "The network connection to YouTube failed."

    if "ffmpeg" in text:
        return "FFmpeg could not process the selected streams."

    if "cookie" in text:
        return (
            "Unable to load the YouTube cookie file. "
            "Upload a fresh Netscape cookies.txt file."
        )

    if LAST_WARNING:
        return LAST_WARNING

    return (
        f"YouTube processing failed "
        f"({type(error).__name__}). "
        "Check the server diagnostic log."
    )


class SafeLogger:
    def debug(self, message):
        pass

    def warning(self, message):
        global LAST_WARNING

        text = str(message).lower()

        if (
            "challenge" in text
            or "signature" in text
            or "javascript" in text
        ):
            LAST_WARNING = (
                "YouTube JavaScript challenge processing failed. "
                "Check Node.js and yt-dlp-ejs."
            )

        elif "po token" in text:
            LAST_WARNING = (
                "YouTube requires additional media authorization "
                "for the available formats."
            )

        elif (
            "cookies" in text
            and (
                "expired" in text
                or "rotated" in text
                or "no longer valid" in text
            )
        ):
            LAST_WARNING = (
                "YouTube rejected the saved cookies. "
                "Upload a fresh cookie export."
            )

        else:
            return

        emit(
            "warning",
            message=LAST_WARNING,
        )

    def error(self, message):
        text = str(message).lower()

        if any(
            marker in text
            for marker in (
                "403",
                "429",
                "sign in",
                "cookie",
                "javascript",
                "format",
                "timed out",
            )
        ):
            emit(
                "warning",
                message=classify_error(
                    RuntimeError(str(message))
                ),
            )


def prepare_cookies():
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

        content = source.read_text(
            encoding="utf-8-sig"
        )

    except UnicodeError:
        raise WorkerError(
            "The YouTube cookie file must be UTF-8 text."
        ) from None

    except OSError:
        raise WorkerError(
            "The configured YouTube cookie file cannot be read."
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
            "Invalid cookie format. "
            "Use Netscape cookies.txt, not JSON."
        )

    normalized = [
        "# Netscape HTTP Cookie File"
    ]

    for line in content.splitlines():
        if not line.strip():
            continue

        if line.startswith("#HttpOnly_"):
            entry = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        else:
            entry = line

        columns = entry.split("\t")

        if len(columns) != 7:
            raise WorkerError(
                "Malformed Netscape cookie entry. "
                "Export a fresh cookies.txt file."
            )

        domain = columns[0].lower().lstrip(".")

        # Only retain relevant Google/YouTube domains.
        if not any(
            domain == suffix
            or domain.endswith("." + suffix)
            for suffix in (
                "youtube.com",
                "google.com",
                "googlevideo.com",
                "youtube-nocookie.com",
            )
        ):
            continue

        if columns[4]:
            try:
                expiration = float(columns[4])

                if (
                    not math.isfinite(expiration)
                    or expiration < 0
                ):
                    raise ValueError

                columns[4] = str(int(expiration))

            except ValueError:
                raise WorkerError(
                    "A YouTube cookie has an invalid expiry date."
                ) from None

        normalized.append("\t".join(columns))

    if len(normalized) == 1:
        raise WorkerError(
            "No YouTube cookies were found in the uploaded file."
        )

    fd = os.open(
        destination,
        os.O_CREAT | os.O_WRONLY | os.O_TRUNC,
        0o600,
    )

    with os.fdopen(
        fd,
        "w",
        encoding="utf-8",
        newline="\n",
    ) as output:
        output.write("\n".join(normalized) + "\n")

    try:
        jar = YoutubeDLCookieJar(str(destination))
        jar.load()

    except Exception:
        raise WorkerError(
            "yt-dlp could not parse the uploaded cookies."
        ) from None

    youtube_cookies = [
        cookie
        for cookie in jar
        if (
            cookie.domain.lstrip(".") == "youtube.com"
            or cookie.domain.endswith(".youtube.com")
        )
    ]

    if not youtube_cookies:
        raise WorkerError(
            "The cookie file contains no YouTube-domain cookies."
        )

    valid = [
        cookie
        for cookie in youtube_cookies
        if cookie.value and not cookie.is_expired()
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
            "Upload cookies exported from your signed-in account."
        )

    emit(
        "diagnostic",
        message="YouTube cookie file validated.",
    )

    return destination


def get_options():
    return {
        "quiet": True,
        "no_warnings": False,
        "logger": SafeLogger(),
        "noplaylist": True,
        "ignoreerrors": False,
        "continuedl": True,
        "overwrites": True,
        "retries": config.YTDLP_RETRIES,
        "fragment_retries": config.YTDLP_RETRIES,
        "extractor_retries": 3,
        "socket_timeout": config.YTDLP_SOCKET_TIMEOUT,
        "concurrent_fragment_downloads": max(
            1,
            config.YTDLP_CONCURRENT_FRAGMENTS or 2,
        ),
        "skip_unavailable_fragments": False,
        "js_runtimes": {
            "node": {},
        },
        "cookiefile": str(COOKIE_FILE),
        "cachedir": False,
        "nopart": False,
        "fixup": "detect_or_warn",
        "noprogress": True,
        "progress_hooks": [progress_hook],
        "restrictfilenames": True,
        "outtmpl": str(
            ROOT / "stream_%(format_id)s.%(ext)s"
        ),
    }


def format_size(fmt):
    return int(
        positive_number(fmt.get("filesize"))
        or positive_number(fmt.get("filesize_approx"))
        or 0
    )


def has_video(fmt):
    return (
        fmt.get("vcodec") not in (None, "none")
        and positive_number(fmt.get("width")) > 0
        and positive_number(fmt.get("height")) > 0
    )


def has_audio(fmt):
    return fmt.get("acodec") not in (None, "none")


def resolution(fmt):
    return min(
        int(positive_number(fmt.get("width"))),
        int(positive_number(fmt.get("height"))),
    )


def audio_bitrate(fmt):
    value = positive_number(fmt.get("abr"))

    if not value and not has_video(fmt):
        value = positive_number(fmt.get("tbr"))

    return value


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
        hdr_rank.get(fmt.get("dynamic_range"), 0),
        positive_number(fmt.get("quality")),
        positive_number(fmt.get("vbr"))
        or positive_number(fmt.get("tbr")),
        not has_audio(fmt),
    )


def audio_rank(fmt):
    return (
        fmt.get("language_preference") or 0,
        positive_number(fmt.get("audio_channels")),
        audio_bitrate(fmt),
        positive_number(fmt.get("asr")),
        not has_video(fmt),
    )


def compatible_audio(fmt):
    codec = (fmt.get("acodec") or "").lower()

    requested = JOB["af"]

    if requested == "m4a":
        if not codec.startswith(("mp4a", "aac")):
            return False

    if requested == "opus":
        if not codec.startswith("opus"):
            return False

    if JOB["mode"] == "video":
        container = JOB["vf"]

        if container == "webm":
            if not codec.startswith(("opus", "vorbis")):
                return False

        if container == "mp4":
            if not codec.startswith(
                ("mp4a", "aac", "opus", "alac")
            ):
                return False

    minimum = int(JOB["aq"])

    if minimum and audio_bitrate(fmt) < minimum:
        return False

    return True


def compatible_video(fmt):
    codec = (fmt.get("vcodec") or "").lower()

    container = JOB["vf"]

    if container == "webm":
        if not codec.startswith(
            ("vp8", "vp9", "vp09", "av01", "av1")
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


def check_disk(required):
    if not config.CHECK_DISK_SPACE:
        return

    free = shutil.disk_usage(ROOT).free

    margin = config.DISK_MARGIN_MB * MIB

    required = int(required) + margin

    if free < required:
        raise WorkerError(
            "Insufficient disk space. "
            f"Required: {required / (1024 ** 3):.2f}GB. "
            f"Available: {free / (1024 ** 3):.2f}GB."
        )


def choose_formats(formats):
    usable = [
        fmt
        for fmt in formats
        if fmt.get("url")
        and fmt.get("format_id") is not None
        and not fmt.get("has_drm")
        and fmt.get("protocol") != "mhtml"
    ]

    if not usable:
        raise WorkerError(
            LAST_WARNING
            or "YouTube returned no usable media streams."
        )

    audio_candidates = [
        fmt
        for fmt in usable
        if has_audio(fmt)
        and compatible_audio(fmt)
    ]

    audio_only = [
        fmt
        for fmt in audio_candidates
        if not has_video(fmt)
    ]

    if not audio_candidates:
        raise WorkerError(
            "No audio stream matches the selected codec "
            "and minimum bitrate. Choose Original / Best available."
        )

    if JOB["mode"] == "audio":
        audio = max(
            audio_only or audio_candidates,
            key=audio_rank,
        )

        return None, audio

    videos = [
        fmt
        for fmt in usable
        if has_video(fmt)
        and compatible_video(fmt)
    ]

    if not videos:
        available = max(
            (
                resolution(fmt)
                for fmt in usable
                if has_video(fmt)
            ),
            default=0,
        )

        raise WorkerError(
            "No video matches the selected quality and container. "
            f"Highest detected resolution: {available}p. "
            "Try Original / MKV."
        )

    video = max(videos, key=video_rank)

    if audio_only:
        audio = max(audio_only, key=audio_rank)

    elif has_audio(video) and compatible_audio(video):
        audio = video

    else:
        audio = max(audio_candidates, key=audio_rank)

    return video, audio


def progress_hook(data):
    global LAST_PROGRESS

    status = data.get("status")

    if status not in ("downloading", "finished"):
        return

    info = data.get("info_dict") or {}

    key = str(info.get("format_id") or "")

    if key not in STREAM_TOTALS:
        return

    downloaded = int(
        positive_number(data.get("downloaded_bytes"))
    )

    total = int(
        positive_number(data.get("total_bytes"))
        or positive_number(data.get("total_bytes_estimate"))
        or STREAM_TOTALS.get(key, 0)
    )

    if status == "finished":
        filename = data.get("filename")

        if filename:
            try:
                downloaded = Path(filename).stat().st_size
            except OSError:
                pass

        downloaded = downloaded or total

        STREAM_FINISHED.add(key)

        if downloaded:
            total = downloaded

    STREAM_DONE[key] = downloaded

    STREAM_TOTALS[key] = max(
        downloaded,
        total,
    )

    now = time.monotonic()

    if (
        status != "finished"
        and now - LAST_PROGRESS < 0.35
    ):
        return

    LAST_PROGRESS = now

    processed = sum(STREAM_DONE.values())

    known = all(
        value > 0
        for value in STREAM_TOTALS.values()
    )

    overall_total = (
        sum(STREAM_TOTALS.values())
        if known
        else 0
    )

    emit(
        "progress",
        done=processed,
        total=overall_total,
        speed=positive_number(data.get("speed")),
    )


def playlist_entries(url):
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
            "Unable to retrieve the YouTube playlist."
        )

    entries = []

    for item in info.get("entries") or []:
        if not item:
            continue

        video_id = item.get("id") or ""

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

    return entries


def run_ffmpeg(arguments):
    emit(
        "diagnostic",
        message="Merging original media streams.",
    )

    try:
        result = subprocess.run(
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
            "FFmpeg is not installed on the server."
        ) from None

    if result.returncode:
        error = (result.stderr or "").lower()

        if "no space left" in error:
            raise WorkerError(
                "Insufficient disk space during FFmpeg merging."
            )

        if "invalid data" in error:
            raise WorkerError(
                "A downloaded media stream is incomplete or invalid."
            )

        raise WorkerError(
            "FFmpeg could not preserve the selected streams "
            "in this container. Choose Original / MKV."
        )


def verify_output(path):
    if not path.is_file() or path.stat().st_size <= 0:
        raise WorkerError(
            "The merged output file is missing or empty."
        )

    if not config.VERIFY_DOWNLOAD:
        return

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height",
                "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )

        streams = json.loads(
            result.stdout
        ).get("streams", [])

    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
    ):
        raise WorkerError(
            "FFprobe could not validate the downloaded media."
        ) from None

    if not any(
        stream.get("codec_type") == "audio"
        for stream in streams
    ):
        raise WorkerError(
            "The downloaded media contains no audio stream."
        )

    if JOB["mode"] == "video":
        videos = [
            stream
            for stream in streams
            if stream.get("codec_type") == "video"
        ]

        if not videos:
            raise WorkerError(
                "The downloaded media contains no video stream."
            )

        actual = max(
            min(
                stream.get("width") or 0,
                stream.get("height") or 0,
            )
            for stream in videos
        )

        if actual < int(JOB["vq"]):
            raise WorkerError(
                "The final video is below the requested "
                "minimum resolution."
            )


def locate_downloads(info, selected, recorded):
    actual = {}

    for entry in info.get("requested_downloads") or []:
        format_id = str(entry.get("format_id") or "")

        filepath = entry.get("filepath")

        if not format_id or not filepath:
            continue

        path = Path(filepath).resolve()

        if (
            path.parent == ROOT
            and path.is_file()
            and path.stat().st_size > 0
        ):
            actual[format_id] = path

    for format_id, path in recorded.items():
        if (
            path.parent == ROOT
            and path.is_file()
            and path.stat().st_size > 0
        ):
            actual.setdefault(format_id, path)

    for fmt in selected:
        format_id = str(fmt["format_id"])

        if format_id in actual:
            continue

        candidates = [
            path
            for path in ROOT.glob("stream_*")
            if path.is_file()
            and path.name.startswith(
                f"stream_{format_id}."
            )
            and not path.name.endswith(
                (".part", ".ytdl", ".tmp")
            )
            and path.stat().st_size > 0
        ]

        if len(candidates) == 1:
            actual[format_id] = candidates[0]
        else:
            raise WorkerError(
                "yt-dlp completed without producing "
                f"the selected media stream ({format_id})."
            )

    return actual


def download_media(url):
    global LAST_PROGRESS

    selected = []
    recorded = {}

    choice = {
        "video": None,
        "audio": None,
    }

    def selector(context):
        formats = context.get("formats") or []

        video, audio = choose_formats(formats)

        choice["video"] = video
        choice["audio"] = audio

        unique = {}

        if video:
            unique[str(video["format_id"])] = video

        unique[str(audio["format_id"])] = audio

        selected.clear()
        selected.extend(unique.values())

        STREAM_TOTALS.clear()
        STREAM_DONE.clear()
        STREAM_FINISHED.clear()

        for fmt in selected:
            key = str(fmt["format_id"])

            STREAM_TOTALS[key] = format_size(fmt)
            STREAM_DONE[key] = 0

        estimated = sum(STREAM_TOTALS.values())

        check_disk(estimated * 2)

        if all(STREAM_TOTALS.values()):
            emit(
                "progress",
                done=0,
                total=estimated,
                speed=0,
            )

        emit(
            "diagnostic",
            message=(
                "Selected native formats: "
                + ", ".join(unique.keys())
            ),
        )

        for fmt in selected:
            yield fmt

    def record_path(data):
        if data.get("status") != "finished":
            return

        info = data.get("info_dict") or {}

        format_id = str(
            info.get("format_id") or ""
        )

        filename = data.get("filename")

        if filename and format_id:
            recorded[format_id] = Path(
                filename
            ).resolve()

    def reject_live(info, *, incomplete=False):
        if info.get("is_live"):
            return "Active livestreams are not supported."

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

    LAST_PROGRESS = 0

    with yt_dlp.YoutubeDL(options) as ydl:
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
            "No downloadable media was selected."
        )

    paths = locate_downloads(
        info,
        selected,
        recorded,
    )

    video = choice["video"]
    audio = choice["audio"]

    audio_path = paths[str(audio["format_id"])]

    title = str(info.get("title") or "YouTube")

    if JOB["mode"] == "audio":
        codec = audio.get("acodec") or ""

        if codec.startswith("opus"):
            extension = "opus"

        elif codec.startswith(("mp4a", "aac")):
            extension = "m4a"

        else:
            extension = "mka"

        output = ROOT / f"media.{extension}"

        check_disk(audio_path.stat().st_size)

        run_ffmpeg([
            "-i", str(audio_path),
            "-map", "0:a:0",
            "-vn",
            "-c:a", "copy",
            str(output),
        ])

        bitrate = audio_bitrate(audio)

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

        video_path = paths[str(video["format_id"])]

        extension = (
            "mkv"
            if JOB["vf"] == "auto"
            else JOB["vf"]
        )

        if extension not in ("mkv", "mp4", "webm"):
            raise WorkerError(
                "Invalid video container."
            )

        output = ROOT / f"media.{extension}"

        check_disk(
            sum(
                path.stat().st_size
                for path in set(paths.values())
            )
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

        arguments.append(str(output))

        run_ffmpeg(arguments)

        quality = (
            f"{video.get('width')}×{video.get('height')} • "
            f"{video.get('fps') or '?'} FPS • "
            f"{video.get('vcodec') or 'Original'}"
        )

    verify_output(output)

    downloaded = sum(
        path.stat().st_size
        for path in set(paths.values())
    )

    emit(
        "progress",
        done=downloaded,
        total=downloaded,
        speed=0,
    )

    for path in set(paths.values()):
        if path != output:
            path.unlink(missing_ok=True)

    return {
        "filename": output.name,
        "title": title[:500],
        "quality": quality,
    }


def main():
    global JOB
    global ROOT
    global COOKIE_FILE

    try:
        JOB = json.loads(sys.stdin.readline())

        ROOT = Path(
            JOB["folder"]
        ).resolve()

        if not ROOT.is_dir():
            raise WorkerError(
                "The task download directory is missing."
            )

        COOKIE_FILE = prepare_cookies()

        if JOB["operation"] == "playlist":
            entries = playlist_entries(
                JOB["url"]
            )

            emit(
                "result",
                entries=entries,
            )

        elif JOB["operation"] == "download":
            result = download_media(
                JOB["url"]
            )

            emit(
                "result",
                **result,
            )

        else:
            raise WorkerError(
                "Unknown download operation."
            )

        return 0

    except Exception as exc:
        emit(
            "error",
            error_type=type(exc).__name__,
            message=classify_error(exc),
        )

        return 1

    finally:
        if COOKIE_FILE is not None:
            try:
                COOKIE_FILE.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
