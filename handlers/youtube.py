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

JOBS = {}
ACTIVE = set()
TASKS = set()

YOUTUBE_RE = re.compile(
    r"https?://(?:(?:www|m|music)\.)?"
    r"(?:youtube\.com|youtu\.be)/[^\s<>]+",
    re.I,
)

CANCEL_RE = re.compile(
    r"^/c_([a-f0-9]{8})(?:@[A-Za-z0-9_]+)?\s*$",
    re.I,
)

VIDEO_FORMATS = {
    "auto": "Original / MKV",
    "mkv": "MKV",
    "mp4": "MP4",
    "webm": "WebM",
}

AUDIO_FORMATS = {
    "auto": "Original",
    "m4a": "M4A / AAC",
    "opus": "Opus",
}

VIDEO_QUALITY = {
    "0": "Best available",
    "4320": "8K minimum",
    "2160": "4K minimum",
    "1440": "2K minimum",
    "1080": "1080p minimum",
    "720": "720p minimum",
}

AUDIO_QUALITY = {
    "0": "Best available",
    "128": "128 kbps minimum",
    "160": "160 kbps minimum",
    "192": "192 kbps minimum",
    "256": "256 kbps minimum",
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

    vq: str = "0"
    aq: str = "0"

    playlist: bool = False
    has_playlist: bool = False

    running: bool = False
    cancelled: bool = False

    message: object = None
    runner: object = None
    transfer: object = None
    reporter: object = None
    process: object = None

    current_url: str = ""

    meter: Meter = field(default_factory=Meter)

    edit_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock
    )

    last_edit: float = 0.0
    next_edit: float = 0.0

    reporting: bool = False

    folder: object = None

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

        return (
            f"Task By {mention} ( #ID{self.key} ) {link}\n"
            f"┟ [{bar}] {percent:.2f}%\n"
            f"┠ Processed → {processed} of {total}\n"
            f"┠ Status → {self.meter.phase}\n"
            f"┠ Speed → {speed}/s\n"
            f"┠ Time → {elapsed} of {estimated} "
            f"( {remaining} )\n"
            f"┖ Stop → /c_{self.key}"
        )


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
):
    job.check()

    payload = {
        "operation": operation,
        "folder": str(folder.resolve()),
        "url": url,
        "mode": job.mode,
        "vf": job.vf,
        "af": job.af,
        "vq": job.vq,
        "aq": job.aq,
        "cookie_source": str(
            Path(
                config.COOKIE_FILES["youtube"]
            ).expanduser().resolve()
        ),
    }

    process_options = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.DEVNULL,
        "limit": 1024 * 1024,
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

        job.process = process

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
                job.meter.update(
                    event.get("done", 0),
                    event.get("total", 0),
                    event.get("speed", 0),
                )

            elif event_type == "diagnostic":
                log.info(
                    "Task %s: %s",
                    job.key,
                    event.get("message", ""),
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

        if failure:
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

        if job.process is process:
            job.process = None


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


async def send_part(
    client,
    job,
    path,
    filename,
    caption,
    offset,
    total_size,
):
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

    try:
        result = await client.send_document(
            chat_id=job.chat,
            document=str(path),
            file_name=filename,
            caption=caption,
            parse_mode=ParseMode.DISABLED,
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
        raise TaskError(
            "Telegram temporarily limited uploads. "
            f"Retry after {int(exc.value)} seconds."
        ) from None

    except asyncio.CancelledError:
        raise

    except (TaskError, TaskStopped):
        raise

    except Exception as exc:
        job.check()

        log.error(
            "Task %s upload error: %s",
            job.key,
            type(exc).__name__,
        )

        raise TaskError(
            "Telegram upload failed "
            f"({type(exc).__name__})."
        ) from None


async def upload_file(
    client,
    job,
    path,
    title,
    quality,
):
    job.check()

    size = path.stat().st_size

    if size <= 0:
        raise TaskError(
            "The downloaded file is empty."
        )

    limit = min(
        config.SPLIT_SIZE_MB,
        3950 if config.ACCOUNT_IS_PREMIUM else 1950,
    ) * MIB

    parts = max(
        1,
        (size + limit - 1) // limit,
    )

    base_name = safe_filename(title)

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

    for index in range(parts):
        job.check()

        offset = index * limit

        length = min(
            limit,
            size - offset,
        )

        temporary = None

        if parts == 1:
            current = path

            filename = (
                base_name + path.suffix
            )

        else:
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

            current = temporary

            filename = (
                f"{base_name}{path.suffix}."
                f"{index + 1:04d}"
            )

        try:
            if temporary:
                await prepare_part(
                    path,
                    temporary,
                    offset,
                    length,
                    job,
                )

            job.check()

            caption = (
                f"{title[:400]}\n\n"
                f"Quality: {quality}\n"
                "Original streams • No re-encoding"
            )

            if parts > 1:
                caption += (
                    f"\nPart {index + 1}/{parts}"
                    "\nJoin all parts in numerical order "
                    "before playback."
                )

            await send_part(
                client,
                job,
                current,
                filename,
                caption,
                offset,
                size,
            )

            job.meter.update(
                offset + length,
                size,
            )

        finally:
            if temporary:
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


async def process_item(
    client,
    job,
    url,
    folder,
):
    job.check()

    job.current_url = url

    job.meter.reset("Download")

    job.reporting = True

    await edit_status(
        job,
        job.progress_text(),
    )

    result = await run_worker(
        job,
        folder,
        url,
        "download",
    )

    job.check()

    filename = result.get("filename") or ""

    if not re.fullmatch(
        r"media\.(?:mkv|mp4|webm|opus|m4a|mka)",
        filename,
    ):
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

    title = result.get(
        "title",
        "YouTube",
    )

    quality = result.get(
        "quality",
        "Original",
    )

    await upload_file(
        client,
        job,
        path,
        title,
        quality,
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

        try:
            job.current_url = job.url

            job.meter.reset("Download")

            job.reporting = True

            if job.playlist:
                metadata = root / "playlist"

                metadata.mkdir(
                    mode=0o700
                )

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

            for index, url in enumerate(
                urls,
                start=1,
            ):
                job.check()

                folder = root / f"item_{index:04d}"

                folder.mkdir(
                    mode=0o700
                )

                try:
                    await process_item(
                        client,
                        job,
                        url,
                        folder,
                    )

                    completed += 1

                except TaskStopped:
                    raise

                except asyncio.CancelledError:
                    raise

                except TaskError as exc:
                    job.check()

                    failed += 1

                    if len(urls) == 1:
                        raise

                    failures.append(
                        f"Item {index}: {str(exc)}"
                    )

                except OSError as exc:
                    job.check()

                    if exc.errno == 28:
                        raise TaskError(
                            "Insufficient storage space."
                        ) from None

                    raise TaskError(
                        "Local filesystem failure "
                        f"({type(exc).__name__})."
                    ) from None

                finally:
                    job.reporting = False

                    await remove_directory(
                        folder
                    )

            return completed, failed, failures

        finally:
            if job.process is not None:
                await terminate_process(
                    job.process
                )

                job.process = None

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
                markup=cancel_menu(job.key),
            )

        else:
            job.current_url = job.url

            job.meter.reset("Download")

            await edit_status(
                job,
                job.progress_text(),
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

        if completed:
            final_text += (
                "\n\nOriginal quality preserved."
            )

    except TaskStopped:
        final_text = (
            f"✖ Task #ID{job.key} cancelled."
        )

    except asyncio.CancelledError:
        job.cancelled = True

        final_text = (
            f"✖ Task #ID{job.key} cancelled."
        )

    except TaskError as exc:
        final_text = (
            f"❌ Task #ID{job.key} failed.\n\n"
            f"{html.escape(str(exc))}"
        )

    except Exception as exc:
        if job.cancelled:
            final_text = (
                f"✖ Task #ID{job.key} cancelled."
            )

        else:
            log.error(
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

        if job.process is not None:
            await terminate_process(
                job.process
            )

            job.process = None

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
                "✖ Cancel",
                callback_data=f"yt:{key}:cancel",
            )
        ]
    ])


def settings_menu(job):
    def button(text, action):
        return Button(
            text,
            callback_data=(
                f"yt:{job.key}:{action}"
            ),
        )

    rows = [
        [
            button(
                "🎬 Video"
                + (
                    " ✓"
                    if job.mode == "video"
                    else ""
                ),
                "video",
            ),

            button(
                "🎵 Audio"
                + (
                    " ✓"
                    if job.mode == "audio"
                    else ""
                ),
                "audio",
            ),
        ]
    ]

    if job.has_playlist:
        rows.append([
            button(
                "📚 Playlist"
                if job.playlist
                else "🎞 Single video",
                "playlist",
            )
        ])

    if job.mode == "video":
        rows.extend([
            [
                button(
                    "🎥 " + VIDEO_FORMATS[job.vf],
                    "vf",
                )
            ],
            [
                button(
                    "📺 " + VIDEO_QUALITY[job.vq],
                    "vq",
                )
            ],
        ])

    rows.extend([
        [
            button(
                "🎧 " + AUDIO_FORMATS[job.af],
                "af",
            )
        ],
        [
            button(
                "🔊 " + AUDIO_QUALITY[job.aq],
                "aq",
            )
        ],
        [
            button(
                "⬇ Download",
                "start",
            ),
            button(
                "✖ Cancel",
                "cancel",
            ),
        ],
    ])

    return Markup(rows)


def cycle(options, current):
    keys = list(options)

    index = keys.index(current)

    return keys[
        (index + 1) % len(keys)
    ]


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

    if hostname in (
        "youtu.be",
        "www.youtu.be",
    ):
        video_id = (
            parsed.path.strip("/")
            .split("/")[0]
        )

    elif parsed.path == "/watch":
        video_id = query.get(
            "v",
            [None],
        )[0]

    else:
        match = re.match(
            r"^/(?:shorts|live|embed|v)/"
            r"([A-Za-z0-9_-]{11})(?:/|$)",
            parsed.path,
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

    return None


async def expire_menu(job):
    await asyncio.sleep(1800)

    if (
        JOBS.get(job.key) is job
        and not job.running
    ):
        JOBS.pop(job.key, None)

        with contextlib.suppress(Exception):
            await job.message.edit_text(
                "⌛ This download menu has expired."
            )


async def receive_url(client, message):
    if not message.from_user:
        return

    match = YOUTUBE_RE.search(
        message.text or ""
    )

    if not match:
        return

    raw_url = match.group(0).rstrip(
        ".,)!]}>"
    )

    url = normalize_youtube_url(raw_url)

    if not url:
        return await message.reply_text(
            "Please provide a valid YouTube video "
            "or playlist URL."
        )

    user = message.from_user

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

    job = Job(
        key=create_key(),
        owner=user.id,
        name=name,
        chat=message.chat.id,
        url=url,
        has_playlist=bool(
            query.get("list")
        ),
        playlist=(
            parsed.path == "/playlist"
        ),
    )

    JOBS[job.key] = job

    try:
        job.message = await message.reply_text(
            (
                "YouTube Downloader\n\n"
                "Choose video or audio.\n"
                "Tap a setting to cycle its options.\n\n"
                "The highest compatible native quality "
                "will be selected.\n"
                "No automatic downscaling or re-encoding."
            ),
            parse_mode=ParseMode.DISABLED,
            reply_markup=settings_menu(job),
        )

    except Exception:
        JOBS.pop(job.key, None)
        raise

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

        await edit_status(
            job,
            f"✖ Task #ID{job.key} cancelled.",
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

    if action == "start":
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

    if action in ("audio", "video"):
        if job.mode == action:
            return await answer_callback(
                query,
                "Already selected.",
            )

        job.mode = action

    elif action == "playlist":
        if urlparse(job.url).path == "/playlist":
            return await answer_callback(
                query,
                "This URL contains only a playlist.",
                True,
            )

        job.playlist = not job.playlist

    elif action == "vf":
        job.vf = cycle(
            VIDEO_FORMATS,
            job.vf,
        )

    elif action == "af":
        job.af = cycle(
            AUDIO_FORMATS,
            job.af,
        )

    elif action == "vq":
        job.vq = cycle(
            VIDEO_QUALITY,
            job.vq,
        )

    elif action == "aq":
        job.aq = cycle(
            AUDIO_QUALITY,
            job.aq,
        )

    else:
        return await answer_callback(
            query,
            "Unknown option.",
        )

    await answer_callback(query)

    try:
        await query.message.edit_reply_markup(
            reply_markup=settings_menu(job)
        )

    except MessageNotModified:
        pass

    except FloodWait as exc:
        log.warning(
            "Menu flood wait: %s seconds",
            exc.value,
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

    log.info(
        "YouTube handler registered: "
        "isolated workers, live progress, "
        "cookie validation and cancellation enabled."
    )
