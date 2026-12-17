from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import time
import uuid

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from pyrogram import filters

from pyrogram.enums import ParseMode

from pyrogram.errors import (
    FloodWait,
    MessageNotModified,
)

from pyrogram.handlers import (
    MessageHandler,
    CallbackQueryHandler,
)

from pyrogram.types import (
    InlineKeyboardButton as Button,
    InlineKeyboardMarkup as Markup,
)

from services import variables as config
from services.database import db
from services.telegram import (
    FORCE_SUB_STILL_NOT_JOINED,
    enforce,
    is_subscribed,
    thumbnail_path,
)


log = logging.getLogger(__name__)

MIB = 1024 * 1024

PROGRESS_INTERVAL = 6.0

DOWNLOAD_DIR = Path(
    config.DOWNLOAD_DIR
).expanduser().resolve()

DOWNLOAD_DIR.mkdir(
    parents=True,
    exist_ok=True,
)

SLOTS = asyncio.Semaphore(
    max(1, config.MAX_CONCURRENT_DOWNLOADS)
)

# Reading the formats of a link (the quality menu) does not take a download slot.
PROBE_SLOTS = asyncio.Semaphore(
    max(2, config.MAX_CONCURRENT_DOWNLOADS * 2)
)

PROBE_TIMEOUT = 420

JOBS = {}
ACTIVE = set()
TASKS = set()

# YouTube answered "this IP is blocked": until this moment (time.monotonic()) new links get the
# explanation right away instead of sending more requests, which would keep the block going.
BLOCKED_UNTIL = 0.0
BLOCKED_REASON = ""

BLOCK_TAG = "[ip-blocked]"

YOUTUBE_RE = re.compile(
    r"https?://(?:(?:www|m|music)\.)?"
    r"(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/[^\s<>]+",
    re.I,
)

CANCEL_RE = re.compile(
    r"^/c_([a-f0-9]{8})(?:@[A-Za-z0-9_]+)?\s*$",
    re.I,
)

OUTPUT_RE = re.compile(
    r"media\.(?:mkv|mp4|webm|opus|m4a|mka|mp3)"
)

VIDEO_FORMATS = {
    "auto": "Auto",
    "mp4": "MP4",
    "mkv": "MKV",
    "webm": "WebM",
}

VIDEO_FORMAT_NAMES = {
    "auto": "Auto (MP4, else MKV)",
    "mp4": "MP4",
    "mkv": "MKV",
    "webm": "WebM",
}

VIDEO_CODECS = {
    "auto": "Best",
    "h264": "H.264",
    "vp9": "VP9",
    "av1": "AV1",
}

AUDIO_FORMATS = {
    "auto": "Original",
    "m4a": "M4A / AAC",
    "opus": "Opus",
    "mp3": "MP3",
}

AUDIO_QUALITY = {
    "0": "Best",
    "128": "128 kbps",
    "160": "160 kbps",
    "192": "192 kbps",
    "256": "256 kbps",
    "320": "320 kbps",
}

# Worker stages shown as the "Status" line of the progress message.
WORKER_PHASES = {
    "YouTube video extraction": "Reading formats",
    "Media download": "Download",
    "Thumbnail": "Thumbnail",
    "FFmpeg stream merging": "Merging",
    "H.264 re-encoding": "Re-encoding (H.264)",
    "MP3 conversion": "Converting (MP3)",
    "M4A conversion": "Converting (M4A)",
    "Opus conversion": "Converting (Opus)",
    "Audio extraction": "Extracting audio",
    "Output verification": "Verifying",
}

# Quality buttons for playlists: an upper limit applied to every video.
PLAYLIST_TIERS = (
    4320,
    2160,
    1440,
    1080,
    720,
    480,
    360,
    240,
    144,
)

VIDEO_SEND = {
    "video": "Video (streamable)",
    "document": "File",
}

AUDIO_SEND = {
    "audio": "Audio",
    "document": "File",
}


class TaskError(Exception):
    """Safe user-facing task failure."""


class TaskStopped(Exception):
    """The requesting user cancelled the task."""


def human_bytes(value):
    value = max(0.0, float(value or 0))

    units = ("B", "KB", "MB", "GB", "TB", "PB")

    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)}B"

            return f"{value:.2f}{unit}"

        value /= 1024

    return "0B"


def human_time(seconds):
    if seconds is None:
        return "--"

    try:
        seconds = float(seconds)

        if not math.isfinite(seconds):
            return "--"

    except (TypeError, ValueError):
        return "--"

    seconds = max(0, int(seconds))

    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)

    parts = []

    if days:
        parts.append(f"{days}d")

    if hours or days:
        parts.append(f"{hours}h")

    if minutes or hours or days:
        parts.append(f"{minutes}m")

    parts.append(f"{seconds}s")

    return "".join(parts)


def progress_bar(percent):
    percent = max(
        0.0,
        min(100.0, float(percent)),
    )

    blocks = 12

    if percent >= 100:
        return "■" * blocks

    scaled = percent * blocks / 100

    filled = int(scaled)

    partial = (
        1
        if scaled - filled > 0.000001
        else 0
    )

    empty = blocks - filled - partial

    return (
        "■" * filled
        + "▩" * partial
        + "□" * empty
    )


def safe_filename(title):
    title = re.sub(
        r'[\\/:*?"<>|\x00-\x1f]',
        "_",
        str(title),
    )

    title = " ".join(title.split()).strip(" .")

    # Leave enough space for the extension and part suffix.
    encoded = title.encode("utf-8")[:180]

    result = encoded.decode(
        "utf-8",
        errors="ignore",
    ).strip()

    return result or "YouTube"


def create_key():
    while True:
        key = uuid.uuid4().hex[:8]

        if key not in JOBS:
            return key


def track_task(coro):
    task = asyncio.create_task(coro)

    TASKS.add(task)

    def finished(done):
        TASKS.discard(done)

        if done.cancelled():
            return

        try:
            error = done.exception()

            if error:
                log.error(
                    "Background task failed: %s",
                    type(error).__name__,
                )

        except asyncio.CancelledError:
            pass

    task.add_done_callback(finished)

    return task


def height_label(height, fps=0):
    height = int(height or 0)

    if height <= 0:
        return "Best"

    text = f"{height}p"

    if fps and int(fps) > 30:
        text += str(int(fps))

    if height >= 4320:
        return "8K " + text

    if height >= 2160:
        return "4K " + text

    if height >= 1440:
        return "2K " + text

    return text


def upload_limits():
    """(split size, hard Telegram limit) in bytes."""
    premium = bool(config.ACCOUNT_IS_PREMIUM)

    limit = min(
        config.SPLIT_SIZE_MB,
        3950 if premium else 1950,
    ) * MIB

    hard = (4000 if premium else 2000) * MIB

    return limit, hard


@dataclass
class Meter:
    phase: str = "Download"

    started: float = field(
        default_factory=time.monotonic
    )

    done: int = 0
    total: int = 0
    speed: float = 0.0

    sample_time: float = field(
        default_factory=time.monotonic
    )

    sample_bytes: int = 0
    last_activity: float = field(
        default_factory=time.monotonic
    )

    def reset(self, phase, total=0):
        now = time.monotonic()

        self.phase = phase
        self.started = now

        self.done = 0
        self.total = max(0, int(total or 0))
        self.speed = 0.0

        self.sample_time = now
        self.sample_bytes = 0
        self.last_activity = now

    def update(self, done, total=0, speed=0):
        now = time.monotonic()

        done = max(0, int(done or 0))
        total = max(0, int(total or 0))

        if done < self.done:
            self.sample_bytes = done
            self.sample_time = now
            self.speed = 0.0

        if done != self.done:
            self.last_activity = now

        self.done = done

        if total:
            self.total = max(done, total)

        elif self.total and done > self.total:
            self.total = done

        interval = now - self.sample_time

        if interval >= 0.8:
            delta = max(
                0,
                self.done - self.sample_bytes,
            )

            instant = delta / interval

            if instant > 0:
                if self.speed > 0:
                    self.speed = (
                        self.speed * 0.65
                        + instant * 0.35
                    )
                else:
                    self.speed = instant

            self.sample_time = now
            self.sample_bytes = self.done

        elif speed and self.speed <= 0:
            self.speed = float(speed)

    def snapshot(self):
        now = time.monotonic()

        elapsed = max(
            0,
            now - self.started,
        )

        speed = self.speed

        if now - self.last_activity > 12:
            speed = 0.0

        if self.total > 0:
            percent = min(
                100.0,
                self.done * 100 / self.total,
            )
        else:
            percent = 0.0

        remaining = None
        estimated = None

        if self.total and self.done >= self.total:
            remaining = 0
            estimated = elapsed

        elif self.total and speed > 0:
            remaining = max(
                0,
                (self.total - self.done) / speed,
            )

            estimated = elapsed + remaining

        return {
            "percent": percent,
            "elapsed": elapsed,
            "remaining": remaining,
            "estimated": estimated,
            "speed": speed,
        }


@dataclass
class Job:
    key: str
    owner: int
    name: str
    chat: int
    url: str

    mode: str = "video"

    vf: str = "auto"
    af: str = "auto"
    vc: str = "auto"

    vq: str = "0"
    aq: str = "0"

    send_video: str = "video"
    send_audio: str = "audio"

    playlist: bool = False
    has_playlist: bool = False
    playlist_only: bool = False

    ready: bool = False
    running: bool = False
    cancelled: bool = False

    # Menu step: "type" (Video / Audio), "quality", "final" (Download).
    step: str = "type"

    info: dict = None
    entries: list = None
    playlist_title: str = ""
    playlist_total: int = 0

    # Proxy (position in YTDLP_PROXY) that last reached YouTube for this task.
    proxy_index: object = None

    # The probe's raw yt-dlp extraction (JSON bytes) and when it was made (time.monotonic()):
    # the download processes it directly instead of extracting the video a second time.
    probe_info: bytes = None
    probe_info_at: float = 0.0

    item_index: int = 0
    total_items: int = 0

    message: object = None
    runner: object = None
    transfer: object = None
    reporter: object = None
    probe_task: object = None

    processes: set = field(default_factory=set)

    user_thumb: object = None

    current_url: str = ""

    meter: Meter = field(default_factory=Meter)
    next_meter: object = None

    edit_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock
    )

    last_edit: float = 0.0
    next_edit: float = 0.0

    reporting: bool = False

    folder: object = None

    @property
    def process(self):
        return next(iter(self.processes), None)

    def check(self):
        if self.cancelled:
            raise TaskStopped()

    def progress_text(self):
        snapshot = self.meter.snapshot()

        percent = snapshot["percent"]

        bar = progress_bar(percent)

        name = html.escape(self.name)

        url = html.escape(
            self.current_url or self.url,
            quote=True,
        )

        mention = (
            f'<a href="tg://user?id={self.owner}">'
            f"{name}</a>"
        )

        link = f'<a href="{url}">[Link]</a>'

        processed = human_bytes(self.meter.done)

        total = (
            human_bytes(self.meter.total)
            if self.meter.total
            else "--"
        )

        speed = human_bytes(
            snapshot["speed"]
        )

        elapsed = human_time(
            snapshot["elapsed"]
        )

        estimated = human_time(
            snapshot["estimated"]
        )

        remaining = human_time(
            snapshot["remaining"]
        )

        text = f"Task By {mention} ( #ID{self.key} ) {link}\n"

        if self.total_items > 1:
            text += f"┠ Item → {self.item_index}/{self.total_items}\n"

        text += (
            f"┟ [{bar}] {percent:.2f}%\n"
            f"┠ Processed → {processed} of {total}\n"
            f"┠ Status → {self.meter.phase}\n"
            f"┠ Speed → {speed}/s\n"
            f"┠ Time → {elapsed} of {estimated} "
            f"( {remaining} )\n"
        )

        if self.next_meter is not None:
            upcoming = self.next_meter.snapshot()

            text += (
                f"┠ Next → item {self.item_index + 1} "
                f"{upcoming['percent']:.0f}% "
                f"at {human_bytes(upcoming['speed'])}/s\n"
            )

        text += f"┖ Stop → /c_{self.key}"

        return text


async def edit_status(
    job,
    text,
    *,
    final=False,
    markup=None,
):
    if not job.message:
        return False

    async with job.edit_lock:
        now = time.monotonic()

        if not final:
            if now < job.next_edit:
                return False

            if now - job.last_edit < PROGRESS_INTERVAL:
                return False

        elif job.next_edit > now:
            await asyncio.sleep(
                job.next_edit - now
            )

        attempts = 2 if final else 1

        for attempt in range(attempts):
            try:
                await job.message.edit_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )

                job.last_edit = time.monotonic()

                return True

            except MessageNotModified:
                job.last_edit = time.monotonic()
                return True

            except FloodWait as exc:
                wait = max(
                    1,
                    int(exc.value),
                ) + 1

                job.next_edit = (
                    time.monotonic() + wait
                )

                if final and attempt == 0:
                    await asyncio.sleep(wait)
                    continue

                return False

            except Exception as exc:
                log.warning(
                    "Task %s status edit failed: %s",
                    job.key,
                    type(exc).__name__,
                )

                return False

    return False


async def progress_reporter(job):
    try:
        while True:
            if job.cancelled:
                return

            if job.reporting:
                await edit_status(
                    job,
                    job.progress_text(),
                )

            await asyncio.sleep(1)

    except asyncio.CancelledError:
        return


async def stop_reporter(job):
    task = job.reporter

    job.reporter = None
    job.reporting = False

    if task and not task.done():
        task.cancel()

        await asyncio.gather(
            task,
            return_exceptions=True,
        )


async def terminate_process(process):
    if process is None:
        return

    if process.returncode is not None:
        return

    try:
        if os.name == "posix":
            os.killpg(
                process.pid,
                signal.SIGTERM,
            )
        else:
            process.terminate()

    except ProcessLookupError:
        pass

    try:
        await asyncio.wait_for(
            process.wait(),
            timeout=4,
        )

    except asyncio.TimeoutError:
        try:
            if os.name == "posix":
                os.killpg(
                    process.pid,
                    signal.SIGKILL,
                )
            else:
                process.kill()

        except ProcessLookupError:
            pass

        await process.wait()


async def run_worker(
    job,
    folder,
    url,
    operation,
    meter=None,
    extra=None,
):
    job.check()

    meter = meter or job.meter

    payload = {
        "operation": operation,
        "folder": str(folder.resolve()),
        "url": url,
        "mode": job.mode,
        "vf": job.vf,
        "af": job.af,
        "vc": job.vc,
        "vq": job.vq,
        "aq": job.aq,
        "max_item_mb": int(config.MAX_FILE_SIZE_MB or 0),
        "cookie_source": str(
            Path(
                config.COOKIE_FILES["youtube"]
            ).expanduser().resolve()
        ),
    }

    if extra:
        payload.update(extra)

    process_options = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.DEVNULL,
        "limit": 16 * 1024 * 1024,
    }

    if os.name == "posix":
        process_options["start_new_session"] = True

    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-m",
            "handlers.yt_worker",
            **process_options,
        )
    )

    process = None

    try:
        try:
            process = await asyncio.shield(spawn)

        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                process = await spawn
                await terminate_process(process)

            raise

        job.processes.add(process)

        job.check()

        process.stdin.write(
            (
                json.dumps(payload)
                + "\n"
            ).encode("utf-8")
        )

        await process.stdin.drain()

        process.stdin.close()

        result = None
        failure = None

        while True:
            line = await process.stdout.readline()

            if not line:
                break

            job.check()

            try:
                event = json.loads(
                    line.decode("utf-8")
                )

            except (
                UnicodeError,
                json.JSONDecodeError,
            ):
                continue

            event_type = event.get("event")

            if event_type == "progress":
                meter.update(
                    event.get("done", 0),
                    event.get("total", 0),
                    event.get("speed", 0),
                )

            elif event_type == "diagnostic":
                message = event.get("message", "")

                if message.startswith("Stage: "):
                    phase = WORKER_PHASES.get(message[7:])

                    if phase:
                        meter.phase = phase

                log.info(
                    "Task %s: %s",
                    job.key,
                    message,
                )

            elif event_type == "warning":
                log.warning(
                    "Task %s: %s",
                    job.key,
                    event.get("message", ""),
                )

            elif event_type == "error":
                failure = event.get(
                    "message",
                    "YouTube processing failed.",
                )

                log.error(
                    "Task %s: %s: %s",
                    job.key,
                    event.get("error_type", "WorkerError"),
                    failure,
                )

            elif event_type == "result":
                result = event

        return_code = await process.wait()

        job.check()

        if failure and failure.startswith(BLOCK_TAG):
            failure = failure[len(BLOCK_TAG):].strip()

            mark_blocked(failure)

        if failure:
            if "unknown worker operation" in failure.lower():
                log.error(
                    "Task %s: handlers/yt_worker.py on the server is an old version "
                    "that does not support the '%s' operation. Deploy the updated "
                    "handlers/yt_worker.py and services/variables.py together with "
                    "handlers/youtube.py.",
                    job.key,
                    operation,
                )

                raise TaskError(
                    "The server is running an outdated download worker "
                    "(handlers/yt_worker.py). Deploy the updated file and restart."
                )

            raise TaskError(failure)

        if return_code != 0:
            if return_code in (-9, 137):
                raise TaskError(
                    "The download worker was terminated. "
                    "Check the server memory limit."
                )

            raise TaskError(
                f"The download worker stopped unexpectedly "
                f"(exit code {return_code}). "
                "Check the deployment dependencies."
            )

        if not result:
            raise TaskError(
                "The download worker returned no result."
            )

        return result

    finally:
        if process is not None:
            await terminate_process(process)

            job.processes.discard(process)


def mark_blocked(reason):
    global BLOCKED_UNTIL
    global BLOCKED_REASON

    cooldown = max(0, int(getattr(config, "YT_BLOCK_COOLDOWN", 600) or 0))

    if not cooldown:
        return

    BLOCKED_UNTIL = time.monotonic() + cooldown
    BLOCKED_REASON = reason

    log.error(
        "YouTube is blocking this server's IP (HTTP 429 / 403). New links are answered "
        "without contacting YouTube for %d s. Fix: set YTDLP_PROXY to a residential / "
        "mobile proxy and redeploy.",
        cooldown,
    )


def blocked_notice():
    """Text for a new link while the IP block pause is active, else None."""
    remaining = BLOCKED_UNTIL - time.monotonic()

    if remaining <= 0:
        return None

    return (
        "⚠️ YouTube is currently blocking this bot's server, so downloads are paused.\n\n"
        + (BLOCKED_REASON or "YouTube answered HTTP 429 / 403.")
        + f"\n\nPlease try again in about {max(1, math.ceil(remaining / 60))} min."
    )


async def run_command(job, *arguments, timeout=None):
    """Run ffmpeg / ffprobe for a job; killed together with the job on cancel."""
    options = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }

    if os.name == "posix":
        options["start_new_session"] = True

    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            **options,
        )

    except FileNotFoundError:
        return 127, b"", "executable not found"

    job.processes.add(process)

    try:
        if timeout:
            output, error = await asyncio.wait_for(
                process.communicate(),
                timeout,
            )
        else:
            output, error = await process.communicate()

        return (
            process.returncode,
            output or b"",
            (error or b"").decode("utf-8", errors="ignore"),
        )

    except asyncio.TimeoutError:
        return -1, b"", "timeout"

    finally:
        await terminate_process(process)

        job.processes.discard(process)


async def media_duration(job, path):
    code, output, _ = await run_command(
        job,
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
        timeout=120,
    )

    if code != 0:
        return 0

    try:
        value = float(output.decode().strip() or 0)

        return int(value) if math.isfinite(value) and value > 0 else 0

    except ValueError:
        return 0


async def make_thumb(job, source, destination):
    """Telegram-ready JPEG thumbnail (max 320 px, below 200 KB), or None."""
    code, _, _ = await run_command(
        job,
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
        str(destination),
        timeout=60,
    )

    if (
        code == 0
        and destination.is_file()
        and 0 < destination.stat().st_size <= 200 * 1024
    ):
        return destination

    with contextlib.suppress(OSError):
        destination.unlink(missing_ok=True)

    return None


async def user_thumbnail(client, job, root):
    """The custom thumbnail from /usersettings, prepared for Telegram, or None."""
    source = Path(
        thumbnail_path(job.owner)
    ).expanduser().resolve()

    if not source.is_file():
        file_id = None

        with contextlib.suppress(Exception):
            file_id = await db.get_thumbnail(job.owner)

        if file_id:
            with contextlib.suppress(Exception):
                source.parent.mkdir(parents=True, exist_ok=True)

                await client.download_media(
                    file_id,
                    file_name=str(source),
                )

    if not source.is_file():
        return None

    return await make_thumb(
        job,
        source,
        root / "user_thumb.jpg",
    )


async def split_playable(job, path, size, limit, hard, duration):
    """Cut a big video / audio into playable parts with ffmpeg (stream copy, at keyframes).
    Returns the part paths, or None when that is not possible (then raw slices are sent)."""
    if duration <= 0:
        return None

    suffix = path.suffix.lower()

    if suffix not in (
        ".mp4",
        ".mkv",
        ".webm",
        ".m4a",
        ".mp3",
        ".opus",
        ".mka",
    ):
        return None

    if config.CHECK_DISK_SPACE:
        free = shutil.disk_usage(path.parent).free

        if free < size + config.DISK_MARGIN_MB * MIB:
            return None

    pieces = max(
        2,
        math.ceil(size / (limit * 0.9)),
    )

    segment = max(
        5.0,
        duration / pieces,
    )

    folder = path.parent / "split"

    await remove_directory(folder)

    folder.mkdir(mode=0o700)

    arguments = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(path),
        "-map",
        "0",
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        f"{segment:.3f}",
        "-reset_timestamps",
        "1",
    ]

    if suffix in (".mp4", ".m4a"):
        arguments.extend(
            [
                "-segment_format_options",
                "movflags=+faststart",
            ]
        )

    arguments.append(
        str(folder / f"part%03d{suffix}")
    )

    job.meter.reset("Splitting")

    code, _, error = await run_command(job, *arguments)

    job.check()

    parts = sorted(
        folder.glob(f"part*{suffix}")
    )

    if (
        code != 0
        or len(parts) < 2
        or any(
            part.stat().st_size <= 0
            or part.stat().st_size > hard
            for part in parts
        )
    ):
        if code != 0:
            log.warning(
                "Task %s: playable split failed: %s",
                job.key,
                error[-300:],
            )

        await remove_directory(folder)

        return None

    return parts


async def prepare_part(
    source,
    destination,
    offset,
    length,
    job,
):
    def copy():
        remaining = length

        with source.open("rb") as src:
            src.seek(offset)

            with destination.open("wb") as dst:
                while remaining:
                    if job.cancelled:
                        raise TaskStopped()

                    chunk = src.read(
                        min(
                            remaining,
                            4 * MIB,
                        )
                    )

                    if not chunk:
                        raise TaskError(
                            "Unexpected end of downloaded file."
                        )

                    dst.write(chunk)

                    remaining -= len(chunk)

    thread = asyncio.create_task(
        asyncio.to_thread(copy)
    )

    try:
        await asyncio.shield(thread)

    except asyncio.CancelledError:
        job.cancelled = True

        await asyncio.gather(
            thread,
            return_exceptions=True,
        )

        raise


async def call_send(method, **arguments):
    """Telegram send_* call; works whether the library names the cover `thumb` or `thumbnail`."""
    try:
        return await method(**arguments)

    except TypeError as exc:
        if "thumb" in str(exc) and "thumb" in arguments:
            arguments["thumbnail"] = arguments.pop("thumb")

            return await method(**arguments)

        raise


async def send_part(
    client,
    job,
    path,
    filename,
    caption,
    offset,
    total_size,
    kind="document",
    meta=None,
):
    meta = dict(meta or {})

    async def progress(current, total):
        if job.cancelled:
            client.stop_transmission()
            return

        job.meter.update(
            min(
                offset + current,
                total_size,
            ),
            total_size,
        )

    attempts = max(
        1,
        int(config.UPLOAD_RETRIES or 1),
    ) + 1

    attempt = 0
    flood_waited = 0

    while True:
        job.check()

        attempt += 1

        thumb = meta.get("thumb")

        thumb = (
            str(thumb)
            if thumb and Path(thumb).is_file()
            else None
        )

        try:
            if kind == "video":
                result = await call_send(
                    client.send_video,
                    chat_id=job.chat,
                    video=str(path),
                    file_name=filename,
                    caption=caption,
                    parse_mode=ParseMode.DISABLED,
                    duration=int(meta.get("duration") or 0),
                    width=int(meta.get("width") or 0),
                    height=int(meta.get("height") or 0),
                    thumb=thumb,
                    supports_streaming=True,
                    progress=progress,
                )

            elif kind == "audio":
                result = await call_send(
                    client.send_audio,
                    chat_id=job.chat,
                    audio=str(path),
                    file_name=filename,
                    caption=caption,
                    parse_mode=ParseMode.DISABLED,
                    duration=int(meta.get("duration") or 0),
                    performer=(meta.get("performer") or None),
                    title=(meta.get("title") or None),
                    thumb=thumb,
                    progress=progress,
                )

            else:
                result = await call_send(
                    client.send_document,
                    chat_id=job.chat,
                    document=str(path),
                    file_name=filename,
                    caption=caption,
                    parse_mode=ParseMode.DISABLED,
                    thumb=thumb,
                    force_document=True,
                    progress=progress,
                )

            job.check()

            if result is None:
                raise TaskError(
                    "Telegram interrupted the upload."
                )

            return result

        except FloodWait as exc:
            wait = max(
                1,
                int(exc.value),
            ) + 1

            flood_waited += wait

            if wait > 900 or flood_waited > 1800:
                raise TaskError(
                    "Telegram temporarily limited uploads. "
                    f"Retry after {int(exc.value)} seconds."
                ) from None

            log.warning(
                "Task %s: upload flood wait %ss",
                job.key,
                wait,
            )

            job.meter.phase = f"Upload (Telegram wait {wait}s)"

            await asyncio.sleep(wait)

            job.meter.phase = "Upload"

            attempt -= 1

            continue

        except asyncio.CancelledError:
            raise

        except TaskStopped:
            raise

        except Exception as exc:
            job.check()

            log.error(
                "Task %s upload error (try %s/%s): %s: %s",
                job.key,
                attempt,
                attempts,
                type(exc).__name__,
                str(exc)[:300],
            )

            if attempt >= attempts:
                if isinstance(exc, TaskError):
                    raise

                raise TaskError(
                    "Telegram upload failed "
                    f"({type(exc).__name__})."
                ) from None

            # A bad thumbnail or media attribute must not stop the upload:
            # first drop the thumbnail, then fall back to a plain file.
            if meta.get("thumb"):
                meta["thumb"] = None

            elif kind != "document":
                kind = "document"

            job.meter.update(
                offset,
                total_size,
            )

            await asyncio.sleep(
                min(30, 3 * attempt)
            )


def make_caption(title, quality, converted, index=0, parts=0, playable=True):
    caption = (
        f"{title[:400]}\n\n"
        f"Quality: {quality}\n"
        + (
            "Converted as requested"
            if converted
            else "Original streams • No re-encoding"
        )
    )

    if parts > 1:
        caption += f"\nPart {index}/{parts}"

        if not playable:
            caption += (
                "\nJoin all parts in numerical order "
                "before playback."
            )

    return caption


async def upload_file(
    client,
    job,
    path,
    result,
    folder,
):
    job.check()

    size = path.stat().st_size

    if size <= 0:
        raise TaskError(
            "The downloaded file is empty."
        )

    limit, hard = upload_limits()

    title = str(
        result.get("title")
        or "YouTube"
    )

    quality = str(
        result.get("quality")
        or "Original"
    )

    converted = bool(result.get("converted"))

    base_name = safe_filename(title)

    suffix = path.suffix.lower()

    if job.mode == "video":
        kind = (
            "video"
            if job.send_video == "video" and suffix == ".mp4"
            else "document"
        )

    else:
        kind = (
            "audio"
            if job.send_audio == "audio"
            else "document"
        )

    thumb = job.user_thumb

    name = str(result.get("thumbnail") or "")

    if not thumb and name == "thumb.jpg":
        candidate = folder / name

        if candidate.is_file():
            thumb = candidate

    meta = {
        "duration": int(result.get("duration") or 0),
        "width": int(result.get("width") or 0),
        "height": int(result.get("height") or 0),
        "thumb": thumb,
        "performer": str(result.get("uploader") or "")[:60],
        "title": title[:60],
    }

    job.meter.reset(
        "Upload",
        size,
    )

    job.reporting = True

    # Phase transitions use the same message and rate limiter.
    await edit_status(
        job,
        job.progress_text(),
    )

    if size <= limit:
        await send_part(
            client,
            job,
            path,
            base_name + suffix,
            make_caption(title, quality, converted),
            0,
            size,
            kind,
            meta,
        )

        job.meter.update(
            size,
            size,
        )

        return

    duration = meta["duration"] or await media_duration(job, path)

    parts = await split_playable(
        job,
        path,
        size,
        limit,
        hard,
        duration,
    )

    if parts:
        path.unlink(missing_ok=True)

        total = sum(
            part.stat().st_size
            for part in parts
        )

        job.meter.reset(
            "Upload",
            total,
        )

        offset = 0

        for index, part in enumerate(parts, start=1):
            job.check()

            part_size = part.stat().st_size

            part_meta = dict(meta)

            part_meta["duration"] = await media_duration(job, part)

            part_meta["title"] = f"{title[:50]} ({index}/{len(parts)})"

            await send_part(
                client,
                job,
                part,
                f"{base_name} - Part {index:02d}{suffix}",
                make_caption(title, quality, converted, index, len(parts)),
                offset,
                total,
                kind,
                part_meta,
            )

            offset += part_size

            job.meter.update(
                offset,
                total,
            )

            part.unlink(missing_ok=True)

        return

    # Raw slices: only when a playable split was not possible.
    count = max(
        1,
        (size + limit - 1) // limit,
    )

    job.meter.reset(
        "Upload",
        size,
    )

    for index in range(count):
        job.check()

        offset = index * limit

        length = min(
            limit,
            size - offset,
        )

        if config.CHECK_DISK_SPACE:
            free = shutil.disk_usage(
                path.parent
            ).free

            margin = (
                config.DISK_MARGIN_MB * MIB
            )

            if free < length + margin:
                raise TaskError(
                    "Insufficient disk space to prepare "
                    "the next Telegram upload part."
                )

        temporary = path.with_name(
            f"part.{index + 1:04d}"
        )

        filename = (
            f"{base_name}{suffix}."
            f"{index + 1:04d}"
        )

        try:
            await prepare_part(
                path,
                temporary,
                offset,
                length,
                job,
            )

            job.check()

            await send_part(
                client,
                job,
                temporary,
                filename,
                make_caption(title, quality, converted, index + 1, count, False),
                offset,
                size,
                "document",
                {"thumb": thumb},
            )

            job.meter.update(
                offset + length,
                size,
            )

        finally:
            temporary.unlink(
                missing_ok=True
            )

    job.check()

    job.meter.update(
        size,
        size,
    )


async def remove_directory(folder):
    if not folder:
        return

    folder = Path(folder)

    if not folder.exists():
        return

    for attempt in range(3):
        try:
            await asyncio.to_thread(
                shutil.rmtree,
                folder,
            )

            return

        except FileNotFoundError:
            return

        except OSError as exc:
            if attempt == 2:
                log.error(
                    "Task directory cleanup failed: %s",
                    type(exc).__name__,
                )

                return

            await asyncio.sleep(
                0.3 * (attempt + 1)
            )


def filesystem_error(exc):
    if getattr(exc, "errno", None) == 28:
        return TaskError(
            "Insufficient storage space."
        )

    return TaskError(
        "Local filesystem failure "
        f"({type(exc).__name__})."
    )


async def download_item(
    job,
    root,
    index,
    url,
    meter,
    multi,
):
    folder = root / f"item_{index:04d}"

    await remove_directory(folder)

    folder.mkdir(
        mode=0o700
    )

    meter.reset("Download")

    extra = {
        "playlist_item": bool(multi),
        "stream_compat": job.mode == "video" and job.send_video == "video",
    }

    if not multi and job.info:
        extra["clients"] = job.info.get("clients") or []
        extra["duration"] = job.info.get("duration") or 0
        extra["use_cookies"] = bool(job.info.get("use_cookies", True))

    if job.proxy_index is not None:
        extra["proxy_index"] = job.proxy_index

    probe_info, job.probe_info = job.probe_info, None

    reuse = int(getattr(config, "YTDLP_INFO_REUSE_SECONDS", 1800) or 0)

    if (
        probe_info
        and not multi
        and not job.playlist
        and url == job.url
        and time.monotonic() - job.probe_info_at < reuse
    ):
        try:
            await asyncio.to_thread(
                (folder / "probe_info.json").write_bytes,
                probe_info,
            )

            extra["info_file"] = "probe_info.json"

        except OSError as exc:
            log.warning(
                "Task %s: probe data could not be handed over (%s) - full extraction.",
                job.key,
                type(exc).__name__,
            )

    del probe_info

    try:
        result = await run_worker(
            job,
            folder,
            url,
            "download",
            meter=meter,
            extra=extra,
        )

        job.check()

        if isinstance(result.get("proxy_index"), int):
            job.proxy_index = result["proxy_index"]

        filename = result.get("filename") or ""

        if not OUTPUT_RE.fullmatch(filename):
            raise TaskError(
                "The download worker returned an invalid output path."
            )

        path = (
            folder / filename
        ).resolve()

        if (
            path.parent != folder.resolve()
            or not path.is_file()
            or path.stat().st_size <= 0
        ):
            raise TaskError(
                "The downloaded output file could not be found."
            )

        return folder, path, result

    except OSError as exc:
        await remove_directory(folder)

        raise filesystem_error(exc) from None

    except BaseException:
        await remove_directory(folder)

        raise


async def log_download(job, url):
    with contextlib.suppress(Exception):
        await db.log_download(
            job.owner,
            url,
            (
                f"video:{job.vq}:{job.vf}:{job.vc}"
                if job.mode == "video"
                else f"audio:{job.af}:{job.aq}"
            ),
        )


async def transfer_job(client, job):
    completed = 0
    failed = 0
    failures = []

    async with SLOTS:
        job.check()

        root = DOWNLOAD_DIR / (
            uuid.uuid4().hex + "_parts"
        )

        root.mkdir(
            parents=True,
            mode=0o700,
        )

        job.folder = root

        next_task = None

        try:
            job.current_url = job.url

            job.meter.reset("Download")

            job.reporting = True

            if job.playlist:
                urls = list(job.entries or [])

                if not urls:
                    metadata = root / "playlist"

                    metadata.mkdir(
                        mode=0o700
                    )

                    job.meter.reset("Reading playlist")

                    try:
                        result = await run_worker(
                            job,
                            metadata,
                            job.url,
                            "playlist",
                        )

                        urls = result.get(
                            "entries",
                            [],
                        )

                        job.playlist_title = result.get("title") or job.playlist_title

                    finally:
                        await remove_directory(
                            metadata
                        )

            else:
                urls = [job.url]

            if not urls:
                raise TaskError(
                    "No downloadable videos were found."
                )

            job.total_items = len(urls)

            job.user_thumb = await user_thumbnail(
                client,
                job,
                root,
            )

            multi = len(urls) > 1

            prefetch = multi and bool(
                getattr(config, "PLAYLIST_PREFETCH", True)
            )

            def start(index, meter):
                return asyncio.create_task(
                    download_item(
                        job,
                        root,
                        index,
                        urls[index - 1],
                        meter,
                        multi,
                    )
                )

            next_task = start(1, job.meter)

            for index in range(1, len(urls) + 1):
                job.check()

                job.item_index = index

                job.current_url = urls[index - 1]

                task, next_task = next_task, None

                if task is None:
                    task = start(index, job.meter)

                item = None

                try:
                    try:
                        item = await task

                    except TaskError as exc:
                        # The prefetch may have run out of disk next to the previous
                        # file: try once more now that it has been removed.
                        if (
                            index > 1
                            and prefetch
                            and "disk space" in str(exc).lower()
                        ):
                            item = await start(index, job.meter)

                        else:
                            raise

                except TaskStopped:
                    raise

                except asyncio.CancelledError:
                    raise

                except TaskError as exc:
                    job.check()

                    failed += 1

                    if not multi:
                        raise

                    failures.append(
                        f"Item {index}: {str(exc)}"
                    )

                if index < len(urls) and prefetch:
                    job.next_meter = Meter()

                    next_task = start(
                        index + 1,
                        job.next_meter,
                    )

                if item:
                    folder, path, result = item

                    try:
                        await upload_file(
                            client,
                            job,
                            path,
                            result,
                            folder,
                        )

                        completed += 1

                        await log_download(
                            job,
                            urls[index - 1],
                        )

                    except TaskStopped:
                        raise

                    except asyncio.CancelledError:
                        raise

                    except TaskError as exc:
                        job.check()

                        failed += 1

                        if not multi:
                            raise

                        failures.append(
                            f"Item {index}: {str(exc)}"
                        )

                    except OSError as exc:
                        job.check()

                        error = filesystem_error(exc)

                        failed += 1

                        if not multi:
                            raise error from None

                        failures.append(
                            f"Item {index}: {str(error)}"
                        )

                    finally:
                        await remove_directory(
                            folder
                        )

                if next_task is not None:
                    job.meter = job.next_meter or Meter()
                    job.next_meter = None

                elif index < len(urls):
                    job.meter.reset("Download")

            return completed, failed, failures

        finally:
            job.reporting = False

            if next_task is not None and not next_task.done():
                next_task.cancel()

                await asyncio.gather(
                    next_task,
                    return_exceptions=True,
                )

            job.next_meter = None

            for process in list(job.processes):
                await terminate_process(
                    process
                )

            job.processes.clear()

            await remove_directory(root)

            job.folder = None


async def execute_job(client, job):
    final_text = None

    try:
        job.check()

        if SLOTS.locked():
            await edit_status(
                job,
                (
                    f"⏳ Task #ID{job.key} is waiting "
                    "for a download slot.\n\n"
                    f"Stop → /c_{job.key}"
                ),
                final=True,
                markup=cancel_menu(job.key),
            )

        else:
            job.current_url = job.url

            job.meter.reset("Download")

            await edit_status(
                job,
                job.progress_text(),
                final=True,
            )

        job.check()

        job.reporter = asyncio.create_task(
            progress_reporter(job)
        )

        job.transfer = asyncio.create_task(
            transfer_job(client, job)
        )

        try:
            completed, failed, failures = (
                await job.transfer
            )

        except asyncio.CancelledError:
            if job.cancelled:
                raise TaskStopped()

            raise

        job.check()

        final_text = (
            "✅ Processing finished\n\n"
            f"Task: #ID{job.key}\n"
            f"Completed: {completed}\n"
            f"Failed: {failed}"
        )

        if failures:
            details = "\n".join(
                html.escape(reason)
                for reason in failures[:6]
            )

            final_text += (
                "\n\n" + details
            )

            if len(failures) > 6:
                final_text += f"\n… and {len(failures) - 6} more."

        if completed:
            final_text += (
                "\n\nConverted as requested."
                if job.mode == "audio" and job.af == "mp3"
                else "\n\nOriginal quality preserved."
            )

    except TaskStopped:
        final_text = (
            f"Task #ID{job.key} cancelled."
        )

    except asyncio.CancelledError:
        job.cancelled = True

        final_text = (
            f"Task #ID{job.key} cancelled."
        )

    except TaskError as exc:
        final_text = (
            f"❌ Task #ID{job.key} failed.\n\n"
            f"{html.escape(str(exc))}"
        )

    except Exception as exc:
        if job.cancelled:
            final_text = (
                f"Task #ID{job.key} cancelled."
            )

        else:
            log.exception(
                "Task %s unexpected failure: %s",
                job.key,
                type(exc).__name__,
            )

            final_text = (
                f"❌ Task #ID{job.key} failed.\n\n"
                f"Unexpected {html.escape(type(exc).__name__)}. "
                "Check the server logs."
            )

    finally:
        await stop_reporter(job)

        if (
            job.transfer
            and not job.transfer.done()
        ):
            job.transfer.cancel()

            await asyncio.gather(
                job.transfer,
                return_exceptions=True,
            )

        for process in list(job.processes):
            await terminate_process(
                process
            )

        job.processes.clear()

        if job.folder:
            await remove_directory(
                job.folder
            )

            job.folder = None

        job.running = False

        ACTIVE.discard(job.owner)

        JOBS.pop(job.key, None)

        if final_text:
            await edit_status(
                job,
                final_text,
                final=True,
            )


def cancel_menu(key):
    return Markup([
        [
            Button(
                "Cancel",
                callback_data=f"yt:{key}:cancel",
            )
        ]
    ])


def quality_options(job):
    """(value, label) of the quality buttons."""
    heights = (job.info or {}).get("heights") or []

    if job.playlist or not heights:
        return [("0", "Best")] + [
            (str(height), height_label(height))
            for height in PLAYLIST_TIERS
        ]

    options = []

    for item in heights:
        label = height_label(
            item.get("height"),
            item.get("fps"),
        )

        if item.get("size"):
            label += " · " + human_bytes(item["size"])

        options.append(
            (str(item.get("height")), label)
        )

    return options


def selected_size(job):
    info = job.info or {}

    if job.playlist or not info:
        return 0

    duration = int(info.get("duration") or 0)

    if job.mode == "audio":
        if job.af == "mp3":
            return int((int(job.aq) or 320) * 1000 / 8 * duration)

        return int(info.get("audio_size") or 0)

    for item in info.get("heights") or []:
        if str(item.get("height")) == job.vq:
            return int(item.get("size") or 0)

    return 0


def menu_text(job):
    info = job.info or {}

    lines = []

    if job.playlist_only:
        lines.append(
            "<b>"
            + html.escape(job.playlist_title or "YouTube playlist")
            + "</b>"
        )

        count = len(job.entries or [])

        line = f"{count} video" + ("s" if count != 1 else "")

        if job.playlist_total > count:
            line += f" (first {count} of {job.playlist_total})"

        lines.append(line)

    else:
        lines.append(
            "<b>"
            + html.escape(info.get("title") or "YouTube")
            + "</b>"
        )

        details = []

        if info.get("uploader"):
            details.append(html.escape(info["uploader"]))

        if info.get("duration"):
            details.append(human_time(info["duration"]))

        if info.get("short"):
            details.append("Shorts")

        if details:
            lines.append(" · ".join(details))

        heights = info.get("heights") or []

        if heights and job.step == "type":
            best = heights[0]

            line = "Best available: " + height_label(best["height"], best.get("fps"))

            if best["height"] < 2160:
                line += " (no 4K / 8K for this video)"

            lines.append(line)

        if job.playlist:
            lines.append(
                "Whole playlist selected. The quality is an upper limit for every video."
            )

    lines.append("")

    if job.step == "type":
        lines.append("Choose what you want to download.")

        return "\n".join(lines)

    if job.mode == "video":
        if job.vq == "0" or job.playlist:
            quality = (
                "Best available"
                if job.vq == "0"
                else "up to " + height_label(job.vq)
            )

        else:
            fps = 0

            for item in info.get("heights") or []:
                if str(item.get("height")) == job.vq:
                    fps = item.get("fps") or 0

            quality = height_label(job.vq, fps)

        if job.step == "quality":
            lines.append("Mode: Video")
            lines.append("Choose the quality.")

            return "\n".join(lines)

        lines.append(f"Mode: Video · Quality: {quality}")
        lines.append(
            f"Format: {VIDEO_FORMAT_NAMES[job.vf]} · Codec: {VIDEO_CODECS[job.vc]} · "
            f"Send as: {VIDEO_SEND[job.send_video]}"
        )

    else:
        if job.step == "quality":
            lines.append("Mode: Audio")
            lines.append("Choose the format and bitrate, then tap Next.")

            return "\n".join(lines)

        lines.append(
            f"Mode: Audio · Format: {AUDIO_FORMATS[job.af]} · "
            f"Bitrate: {AUDIO_QUALITY[job.aq]}"
        )
        lines.append(f"Send as: {AUDIO_SEND[job.send_audio]}")

    size = selected_size(job)

    if size:
        lines.append(f"Estimated size: ≈ {human_bytes(size)}")

        limit, _ = upload_limits()

        if size > limit:
            lines.append(
                f"Above {human_bytes(limit)}, it will be sent in "
                f"{math.ceil(size / limit)} parts."
            )

    lines.append("")
    lines.append("Tap Download to start.")

    return "\n".join(lines)


def settings_menu(job):
    def button(text, action):
        return Button(
            text,
            callback_data=(
                f"yt:{job.key}:{action}"
            ),
        )

    def mark(text, selected):
        return f"[{text}]" if selected else text

    def grid(buttons, width):
        return [
            buttons[index:index + width]
            for index in range(0, len(buttons), width)
        ]

    rows = []

    if job.step == "type":
        row = []

        if job.playlist_only or job.playlist or not job.info or job.info.get("heights"):
            row.append(button("Video", "video"))

        row.append(button("Audio", "audio"))

        rows.append(row)

        if job.has_playlist and not job.playlist_only:
            rows.append([
                button(mark("This video", not job.playlist), "single"),
                button(mark("Whole playlist", job.playlist), "playlist"),
            ])

        rows.append([button("Cancel", "cancel")])

        return Markup(rows)

    if job.step == "quality":
        if job.mode == "video":
            rows.extend(
                grid(
                    [
                        button(label, f"q:{value}")
                        for value, label in quality_options(job)
                    ],
                    2,
                )
            )

        else:
            rows.append([button("Format", "noop")])

            rows.extend(
                grid(
                    [
                        button(mark(label, job.af == value), f"af:{value}")
                        for value, label in AUDIO_FORMATS.items()
                    ],
                    2,
                )
            )

            rows.append([button("Bitrate", "noop")])

            rows.extend(
                grid(
                    [
                        button(mark(label, job.aq == value), f"aq:{value}")
                        for value, label in AUDIO_QUALITY.items()
                    ],
                    3,
                )
            )

            rows.append([button("Next", "next")])

        rows.append([
            button("Back", "back"),
            button("Cancel", "cancel"),
        ])

        return Markup(rows)

    # Final step: Download.
    if job.mode == "video":
        rows.append([button("Format", "noop")])

        rows.append([
            button(mark(label, job.vf == value), f"vf:{value}")
            for value, label in VIDEO_FORMATS.items()
        ])

        rows.append([button("Codec", "noop")])

        rows.append([
            button(mark(label, job.vc == value), f"vc:{value}")
            for value, label in VIDEO_CODECS.items()
        ])

        rows.append([
            button(mark("As video", job.send_video == "video"), "sv:video"),
            button(mark("As file", job.send_video == "document"), "sv:document"),
        ])

    else:
        rows.append([
            button(mark("As audio", job.send_audio == "audio"), "sa:audio"),
            button(mark("As file", job.send_audio == "document"), "sa:document"),
        ])

    rows.append([button("Download", "start")])

    rows.append([
        button("Back", "back"),
        button("Cancel", "cancel"),
    ])

    return Markup(rows)


def cycle(options, current):
    keys = list(options)

    index = keys.index(current)

    return keys[
        (index + 1) % len(keys)
    ]


CHANNEL_RE = re.compile(
    r"^/(@[^/?#\s]+|channel/UC[A-Za-z0-9_-]{22}|c/[^/?#\s]+|user/[^/?#\s]+)"
    r"(?:/(videos|shorts|streams|featured|playlists|releases|podcasts|live|community|about))?/?$",
    re.I,
)


def normalize_youtube_url(url):
    parsed = urlparse(url)

    hostname = (
        parsed.hostname or ""
    ).lower()

    allowed = {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }

    if hostname not in allowed:
        return None

    query = parse_qs(
        parsed.query
    )

    playlist_id = query.get(
        "list",
        [None],
    )[0]

    if playlist_id and not re.fullmatch(
        r"[A-Za-z0-9_-]{2,150}",
        playlist_id,
    ):
        playlist_id = None

    video_id = None

    path = parsed.path or "/"

    if hostname in (
        "youtu.be",
        "www.youtu.be",
    ):
        video_id = (
            path.strip("/")
            .split("/")[0]
        )

    elif path.rstrip("/") == "/watch":
        video_id = query.get(
            "v",
            [None],
        )[0]

    else:
        match = re.match(
            r"^/(?:shorts|live|embed|v|e)/"
            r"([A-Za-z0-9_-]{11})(?:/|$)",
            path,
        )

        if match:
            video_id = match.group(1)

    if video_id and re.fullmatch(
        r"[A-Za-z0-9_-]{11}",
        video_id,
    ):
        result = (
            "https://www.youtube.com/watch?v="
            + video_id
        )

        if playlist_id:
            result += (
                "&list=" + playlist_id
            )

        return result

    if playlist_id:
        return (
            "https://www.youtube.com/playlist?list="
            + playlist_id
        )

    channel = CHANNEL_RE.match(path)

    if channel and hostname not in ("youtu.be", "www.youtu.be"):
        tab = (channel.group(2) or "videos").lower()

        if tab not in ("videos", "shorts", "streams"):
            tab = "videos"

        return (
            "https://www.youtube.com/"
            + channel.group(1)
            + "/"
            + tab
        )

    return None


def is_playlist_only(url):
    parsed = urlparse(url)

    return (
        parsed.path == "/playlist"
        or bool(CHANNEL_RE.match(parsed.path))
    )


async def expire_menu(job):
    await asyncio.sleep(1800)

    if (
        JOBS.get(job.key) is job
        and not job.running
    ):
        JOBS.pop(job.key, None)

        job.cancelled = True

        if job.probe_task and not job.probe_task.done():
            job.probe_task.cancel()

        with contextlib.suppress(Exception):
            await job.message.edit_text(
                "This download menu has expired."
            )


async def probe_job(job):
    root = DOWNLOAD_DIR / (
        uuid.uuid4().hex + "_parts"
    )

    root.mkdir(
        parents=True,
        mode=0o700,
    )

    try:
        async with PROBE_SLOTS:
            job.check()

            if job.playlist_only:
                result = await asyncio.wait_for(
                    run_worker(
                        job,
                        root,
                        job.url,
                        "playlist",
                    ),
                    PROBE_TIMEOUT,
                )

                job.entries = list(result.get("entries") or [])
                job.playlist_title = str(result.get("title") or "")
                job.playlist_total = int(result.get("total") or len(job.entries))

            else:
                result = await asyncio.wait_for(
                    run_worker(
                        job,
                        root,
                        job.url,
                        "probe",
                    ),
                    PROBE_TIMEOUT,
                )

                if result.get("is_live"):
                    raise TaskError(
                        "This is a live stream or an upcoming premiere. "
                        "It can be downloaded after it has ended."
                    )

                job.info = result

                if isinstance(result.get("proxy_index"), int):
                    job.proxy_index = result["proxy_index"]

                if result.get("info_file") == "probe_info.json":
                    with contextlib.suppress(OSError):
                        job.probe_info = await asyncio.to_thread(
                            (root / "probe_info.json").read_bytes
                        )

                        job.probe_info_at = time.monotonic()

                heights = result.get("heights") or []

                if heights:
                    job.vq = str(heights[0]["height"])

                else:
                    job.mode = "audio"

        job.check()

        job.ready = True

        await edit_status(
            job,
            menu_text(job),
            final=True,
            markup=settings_menu(job),
        )

    except (TaskStopped, asyncio.CancelledError):
        pass

    except asyncio.TimeoutError:
        JOBS.pop(job.key, None)

        await edit_status(
            job,
            "YouTube took too long to answer. Please send the link again.",
            final=True,
        )

    except TaskError as exc:
        JOBS.pop(job.key, None)

        await edit_status(
            job,
            "Could not read this link.\n\n" + html.escape(str(exc)),
            final=True,
        )

    except Exception as exc:
        JOBS.pop(job.key, None)

        log.exception(
            "Task %s probe failure: %s",
            job.key,
            type(exc).__name__,
        )

        await edit_status(
            job,
            f"Could not read this link ({html.escape(type(exc).__name__)}).",
            final=True,
        )

    finally:
        for process in list(job.processes):
            await terminate_process(process)

        job.processes.clear()

        await remove_directory(root)

        job.probe_task = None


async def receive_url(client, message):
    if not message.from_user:
        return

    match = YOUTUBE_RE.search(
        message.text or ""
    )

    if not match:
        return

    if not await enforce(client, message):
        return

    user = message.from_user

    with contextlib.suppress(Exception):
        await db.add_user(
            user.id,
            user.first_name or "there",
            user.username,
        )

    notice = blocked_notice()

    if notice and user.id not in config.ADMIN_IDS:
        return await message.reply_text(
            notice,
            parse_mode=ParseMode.DISABLED,
            disable_web_page_preview=True,
        )

    raw_url = match.group(0).rstrip(
        ".,)!]}>"
    )

    url = normalize_youtube_url(raw_url)

    if not url:
        return await message.reply_text(
            "Please provide a valid YouTube video, Shorts, "
            "playlist or channel URL."
        )

    name = " ".join(
        part
        for part in (
            user.first_name,
            user.last_name,
        )
        if part
    )

    name = (
        " ".join(name.split())[:80]
        or user.username
        or str(user.id)
    )

    parsed = urlparse(url)

    query = parse_qs(
        parsed.query
    )

    playlist_only = is_playlist_only(url)

    job = Job(
        key=create_key(),
        owner=user.id,
        name=name,
        chat=message.chat.id,
        url=url,
        has_playlist=bool(
            query.get("list")
        ) or playlist_only,
        playlist=playlist_only,
        playlist_only=playlist_only,
    )

    JOBS[job.key] = job

    try:
        job.message = await message.reply_text(
            "Processing",
            parse_mode=ParseMode.DISABLED,
            reply_markup=cancel_menu(job.key),
        )

    except Exception:
        JOBS.pop(job.key, None)
        raise

    job.probe_task = track_task(
        probe_job(job)
    )

    track_task(
        expire_menu(job)
    )


async def request_cancel(job):
    if job.cancelled:
        return

    job.cancelled = True
    job.reporting = False

    if not job.running:
        JOBS.pop(job.key, None)

        if job.probe_task and not job.probe_task.done():
            job.probe_task.cancel()

        await edit_status(
            job,
            f"Task #ID{job.key} cancelled.",
            final=True,
        )

        return

    if (
        job.transfer
        and not job.transfer.done()
    ):
        job.transfer.cancel()


async def cancel_command(client, message):
    if not message.from_user:
        return

    match = CANCEL_RE.fullmatch(
        (message.text or "").strip()
    )

    if not match:
        return

    key = match.group(1).lower()

    job = JOBS.get(key)

    if not job:
        return await message.reply_text(
            "This task has finished, expired or does not exist."
        )

    if (
        message.from_user.id != job.owner
        or message.chat.id != job.chat
    ):
        return await message.reply_text(
            "You cannot cancel another user's task."
        )

    await request_cancel(job)


async def answer_callback(
    query,
    text="",
    alert=False,
):
    try:
        await query.answer(
            text,
            show_alert=alert,
        )

    except Exception as exc:
        log.debug(
            "Callback answer failed: %s",
            type(exc).__name__,
        )


def apply_action(job, action):
    """Change one menu setting. True = changed, False = already selected,
    a string = refused (shown to the user), None = unknown action."""
    if action == "back":
        if job.step == "final":
            job.step = "quality"

        elif job.step == "quality":
            job.step = "type"

        else:
            return False

        return True

    if action == "next":
        if job.step != "quality":
            return False

        job.step = "final"

        return True

    if action in ("audio", "video"):
        if (
            action == "video"
            and not job.playlist
            and job.info
            and not job.info.get("heights")
        ):
            return "This video has no video streams, only audio."

        job.mode = action
        job.step = "quality"

        return True

    if action in ("single", "playlist"):
        if job.playlist_only:
            return "This link is a playlist / channel only."

        wanted = action == "playlist"

        if job.playlist == wanted:
            return False

        job.playlist = wanted

        values = [value for value, _ in quality_options(job)]

        if job.vq not in values:
            job.vq = values[0] if not wanted else "0"

        if not wanted and job.info and not job.info.get("heights"):
            job.mode = "audio"

        return True

    if action == "playlist_toggle":
        return apply_action(job, "single" if job.playlist else "playlist")

    name, _, value = action.partition(":")

    if not value:
        legacy = {
            "vf": ("vf", VIDEO_FORMATS),
            "af": ("af", AUDIO_FORMATS),
            "aq": ("aq", AUDIO_QUALITY),
        }

        if name in legacy:
            attribute, options = legacy[name]
            setattr(job, attribute, cycle(options, getattr(job, attribute)))
            return True

        return None

    if name == "q":
        values = [option for option, _ in quality_options(job)]

        if value not in values:
            return None

        job.vq = value
        job.step = "final"

        return True

    targets = {
        "vf": ("vf", VIDEO_FORMATS),
        "vc": ("vc", VIDEO_CODECS),
        "af": ("af", AUDIO_FORMATS),
        "aq": ("aq", AUDIO_QUALITY),
        "sv": ("send_video", VIDEO_SEND),
        "sa": ("send_audio", AUDIO_SEND),
    }

    if name not in targets:
        return None

    attribute, options = targets[name]

    if value not in options:
        return None

    if getattr(job, attribute) == value:
        return False

    setattr(job, attribute, value)

    return True


async def youtube_callback(client, query):
    if (
        not query.data
        or not query.from_user
        or not query.message
    ):
        return

    try:
        _, key, action = query.data.split(
            ":",
            2,
        )

    except ValueError:
        return

    job = JOBS.get(key)

    if not job:
        return await answer_callback(
            query,
            "This download menu has expired.",
            True,
        )

    if (
        query.from_user.id != job.owner
        or query.message.chat.id != job.chat
    ):
        return await answer_callback(
            query,
            "This task belongs to another user.",
            True,
        )

    if action == "cancel":
        await answer_callback(
            query,
            "Cancelling...",
        )

        await request_cancel(job)

        return

    if action == "noop":
        return await answer_callback(
            query,
            "Pick one of the options below.",
        )

    if job.running:
        return await answer_callback(
            query,
            "This task is already running.",
        )

    if job.cancelled:
        return await answer_callback(
            query,
            "This task was cancelled.",
        )

    if not job.ready:
        return await answer_callback(
            query,
            "Still reading the link, one moment…",
        )

    if action == "start":
        if job.step != "final":
            return await answer_callback(
                query,
                "Pick the options first.",
            )

        if not await is_subscribed(client, query.from_user.id):
            return await answer_callback(
                query,
                FORCE_SUB_STILL_NOT_JOINED,
                True,
            )

        if job.owner in ACTIVE:
            return await answer_callback(
                query,
                "You already have an active task.",
                True,
            )

        job.running = True
        job.message = query.message

        ACTIVE.add(job.owner)

        job.runner = track_task(
            execute_job(
                client,
                job,
            )
        )

        await answer_callback(
            query,
            "Task started.",
        )

        return

    changed = apply_action(job, action)

    if changed is None:
        return await answer_callback(
            query,
            "Unknown option.",
        )

    if changed is False:
        return await answer_callback(
            query,
            "Already selected.",
        )

    if isinstance(changed, str):
        return await answer_callback(
            query,
            changed,
            True,
        )

    await answer_callback(query)

    try:
        await query.message.edit_text(
            menu_text(job),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=settings_menu(job),
        )

    except MessageNotModified:
        pass

    except FloodWait as exc:
        log.warning(
            "Menu flood wait: %s seconds",
            exc.value,
        )

    except Exception as exc:
        log.warning(
            "Menu update failed: %s",
            type(exc).__name__,
        )


def register_youtube(bot):
    bot.add_handler(
        MessageHandler(
            cancel_command,
            filters.private
            & filters.text
            & filters.regex(CANCEL_RE),
        ),
        group=19,
    )

    bot.add_handler(
        MessageHandler(
            receive_url,
            filters.private
            & filters.text
            & filters.regex(YOUTUBE_RE),
        ),
        group=20,
    )

    bot.add_handler(
        CallbackQueryHandler(
            youtube_callback,
            filters.regex(r"^yt:"),
        ),
        group=20,
    )

    if (
        not str(getattr(config, "YTDLP_PROXY", "") or "").strip()
        and getattr(config, "WARP_PROXY", "off") == "off"
    ):
        log.warning(
            "YTDLP_PROXY is not set: yt-dlp connects to YouTube from this server's own IP. "
            "Datacenter IPs (Render, Koyeb, Heroku ...) are often blocked by YouTube "
            "(HTTP 429 / 403, 'Only images are available'). Set YTDLP_PROXY to a "
            "residential or mobile proxy if downloads fail."
        )

    log.info(
        "YouTube handler registered: "
        "videos, Shorts, playlists, channels and audio; quality menu up to 8K; "
        "isolated workers, parallel fragments, pooled uploads, "
        "live progress and cancellation enabled."
    )
