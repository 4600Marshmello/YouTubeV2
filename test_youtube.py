"""
YouTubeV2 downloader diagnostics.

Examples:

    python test_youtube.py

    python test_youtube.py "https://www.youtube.com/watch?v=VIDEO_ID"

    python test_youtube.py "https://www.youtube.com/watch?v=VIDEO_ID" --download

Run this script from the repository root.

Cookie contents are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import time

from http.cookiejar import MozillaCookieJar
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import parse_qs, urlparse


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

log = logging.getLogger("youtube-diagnostics")


class DiagnosticError(Exception):
    """Expected diagnostic failure."""


def success(message: str) -> None:
    print(f"[OK] {message}", flush=True)


def warning(message: str) -> None:
    print(f"[WARNING] {message}", flush=True)


def check_package(package: str) -> str:
    try:
        installed = version(package)
    except PackageNotFoundError:
        raise DiagnosticError(
            f"{package} is not installed. "
            "Reinstall requirements.txt."
        ) from None

    success(f"{package}: {installed}")
    return installed


def check_binary(name: str) -> str:
    executable = shutil.which(name)

    if not executable:
        raise DiagnosticError(
            f"{name} was not found in PATH."
        )

    flag = "--version" if name == "node" else "-version"

    try:
        result = subprocess.run(
            [executable, flag],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiagnosticError(
            f"Unable to execute {name}: "
            f"{type(exc).__name__}"
        ) from None

    output = (
        result.stdout.strip()
        or result.stderr.strip()
    )

    first_line = (
        output.splitlines()[0]
        if output
        else executable
    )

    success(f"{name}: {first_line}")

    if name == "node":
        match = re.search(r"v?(\d+)\.", first_line)

        if not match or int(match.group(1)) < 22:
            raise DiagnosticError(
                "Node.js 22 or newer is required."
            )

    return executable


def validate_url(url: str) -> str:
    parsed = urlparse(url)

    allowed_hosts = {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }

    hostname = (parsed.hostname or "").lower()

    if (
        parsed.scheme not in {"http", "https"}
        or hostname not in allowed_hosts
    ):
        raise DiagnosticError(
            "Supply a valid YouTube video URL."
        )

    video_id = None

    if hostname in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/")[0]

    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get(
            "v", [None]
        )[0]

    else:
        match = re.match(
            r"^/(?:shorts|embed|live)/([\w-]{11})",
            parsed.path,
        )

        if match:
            video_id = match.group(1)

    if not video_id or not re.fullmatch(
        r"[A-Za-z0-9_-]{11}", video_id
    ):
        raise DiagnosticError(
            "A single YouTube video URL is required."
        )

    return (
        "https://www.youtube.com/watch?v="
        + video_id
    )


def validate_cookies(
    source: Path,
    destination: Path,
) -> Path:

    if not source.is_file():
        raise DiagnosticError(
            f"YouTube cookies were not found at {source}. "
            "Upload cookies using /botsettings."
        )

    if source.stat().st_size == 0:
        raise DiagnosticError(
            "The YouTube cookies file is empty."
        )

    try:
        content = source.read_text(
            encoding="utf-8-sig"
        )
    except (OSError, UnicodeError):
        raise DiagnosticError(
            "Unable to read cookies as UTF-8 text."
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
        raise DiagnosticError(
            "Invalid cookies format. "
            "Export cookies in Netscape cookies.txt format."
        )

    destination.write_text(
        content.rstrip("\n") + "\n",
        encoding="utf-8",
    )

    destination.chmod(0o600)

    jar = MozillaCookieJar(str(destination))

    try:
        jar.load(
            ignore_discard=True,
            ignore_expires=True,
        )
    except Exception:
        raise DiagnosticError(
            "The cookie file could not be parsed. "
            "Export a fresh Netscape cookies.txt file."
        ) from None

    youtube_cookies = []

    for cookie in jar:
        domain = cookie.domain.lower().lstrip(".")

        if (
            domain == "youtube.com"
            or domain.endswith(".youtube.com")
        ):
            youtube_cookies.append(cookie)

    if not youtube_cookies:
        raise DiagnosticError(
            "The file contains no YouTube-domain cookies."
        )

    now = time.time()

    valid_cookies = [
        cookie
        for cookie in youtube_cookies
        if (
            cookie.expires is None
            or cookie.expires == 0
            or cookie.expires > now
        )
    ]

    if not valid_cookies:
        raise DiagnosticError(
            "All YouTube cookies appear to have expired."
        )

    success("Netscape cookie format validated.")

    success(
        f"YouTube cookies found: "
        f"{len(youtube_cookies)}"
    )

    success(
        f"Non-expired YouTube cookies: "
        f"{len(valid_cookies)}"
    )

    authentication_names = {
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

    has_session = any(
        cookie.name in authentication_names
        and bool(cookie.value)
        for cookie in valid_cookies
    )

    if has_session:
        success(
            "Account-session cookies detected."
        )
    else:
        warning(
            "No recognizable account-session cookies "
            "were found. The export may be anonymous."
        )

    warning(
        "Cookie format validation does not guarantee "
        "that YouTube still accepts this session."
    )

    return destination


def classify_error(error: Exception) -> str:
    text = str(error).lower()

    if (
        "sign in to confirm" in text
        or "not a bot" in text
        or "login required" in text
    ):
        return (
            "YouTube requires authentication or rejected "
            "the current session. Check the cookie export."
        )

    if (
        "cookies are no longer valid" in text
        or "cookies have expired" in text
        or "cookies have been rotated" in text
    ):
        return (
            "The supplied YouTube cookies are no longer valid."
        )

    if (
        "http error 403" in text
        or "403 forbidden" in text
    ):
        return (
            "YouTube returned HTTP 403. "
            "Media access was refused by the server."
        )

    if (
        "http error 429" in text
        or "too many requests" in text
    ):
        return (
            "YouTube rate-limited the requests. "
            "Stop retrying and wait before testing again."
        )

    if (
        "javascript" in text
        or "challenge solving" in text
        or "signature extraction failed" in text
        or "nsig extraction failed" in text
    ):
        return (
            "JavaScript challenge processing failed. "
            "Verify yt-dlp, yt-dlp-ejs and Node.js."
        )

    if (
        "requested format is not available" in text
        or "no video formats" in text
    ):
        return (
            "The requested video format is unavailable."
        )

    if "private video" in text:
        return (
            "Private video. The configured account "
            "does not appear to have access."
        )

    if (
        "video unavailable" in text
        or "video has been removed" in text
    ):
        return (
            "The requested video is unavailable."
        )

    if "no space left" in text:
        return "Insufficient free disk space."

    if (
        "timed out" in text
        or "timeout" in text
    ):
        return "The network request timed out."

    if "ffmpeg" in text:
        return "FFmpeg processing failed."

    return (
        f"Unexpected failure: {type(error).__name__}. "
        "Check the application logs for additional details."
    )


class DiagnosticLogger:
    """
    Report relevant warning categories without printing
    cookie values, signed media URLs or HTTP headers.
    """

    def debug(self, message):
        return

    def warning(self, message):
        text = str(message).lower()

        categories = {
            "challenge": "JavaScript challenge warning.",
            "javascript": "JavaScript runtime warning.",
            "signature": "Signature processing warning.",
            "cookie": "Cookie or session warning.",
            "po token": "YouTube media authorization warning.",
            "format": "Video format availability warning.",
            "rate": "Possible request rate warning.",
        }

        for keyword, description in categories.items():
            if keyword in text:
                warning(description)
                return

        warning("yt-dlp reported an extraction warning.")

    def error(self, message):
        warning(
            classify_error(RuntimeError(str(message)))
        )


def inspect_video(
    url: str,
    cookie_file: Path,
) -> None:

    import yt_dlp

    options = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "ignoreerrors": False,
        "skip_download": True,
        "cookiefile": str(cookie_file),
        "js_runtimes": {
            "node": {},
        },
        "socket_timeout": 30,
        "retries": 2,
        "extractor_retries": 2,
        "fragment_retries": 2,
        "format": "bv*+ba/b",
        "logger": DiagnosticLogger(),
    }

    print(
        "\nTesting YouTube information extraction...",
        flush=True,
    )

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(
                url,
                download=False,
            )
    except Exception as exc:
        raise DiagnosticError(
            classify_error(exc)
        ) from None

    if not info:
        raise DiagnosticError(
            "YouTube returned no video information."
        )

    if info.get("is_live"):
        raise DiagnosticError(
            "Active livestreams are not supported by this test."
        )

    formats = [
        fmt
        for fmt in info.get("formats") or []
        if fmt.get("url")
        and not fmt.get("has_drm")
    ]

    videos = [
        fmt
        for fmt in formats
        if fmt.get("vcodec") not in (None, "none")
    ]

    audios = [
        fmt
        for fmt in formats
        if fmt.get("acodec") not in (None, "none")
    ]

    if not videos:
        raise DiagnosticError(
            "No usable video streams were returned."
        )

    if not audios:
        raise DiagnosticError(
            "No usable audio streams were returned."
        )

    resolutions = sorted(
        {
            min(
                int(fmt["width"]),
                int(fmt["height"]),
            )
            for fmt in videos
            if fmt.get("width")
            and fmt.get("height")
        }
    )

    codecs = sorted(
        {
            str(fmt.get("acodec"))
            for fmt in audios
            if fmt.get("acodec")
        }
    )

    success("Video information extracted successfully.")

    success(
        f"Video duration: "
        f"{info.get('duration') or 'Unknown'} seconds"
    )

    success(
        f"Usable video formats: {len(videos)}"
    )

    success(
        f"Usable audio formats: {len(audios)}"
    )

    if resolutions:
        success(
            "Available resolutions: "
            + ", ".join(
                f"{resolution}p"
                for resolution in resolutions
            )
        )

        success(
            f"Highest available resolution: "
            f"{max(resolutions)}p"
        )

    if codecs:
        success(
            "Audio codecs: " + ", ".join(codecs)
        )


def verify_media(path: Path) -> None:

    if not path.is_file():
        raise DiagnosticError(
            "The downloader did not create an output file."
        )

    if path.stat().st_size == 0:
        raise DiagnosticError(
            "The downloaded output file is empty."
        )

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height:"
                "format=duration,size",
                "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )

        metadata = json.loads(result.stdout)

    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
    ):
        raise DiagnosticError(
            "FFprobe could not read the downloaded media."
        ) from None

    streams = metadata.get("streams") or []

    video_streams = [
        stream
        for stream in streams
        if stream.get("codec_type") == "video"
    ]

    audio_streams = [
        stream
        for stream in streams
        if stream.get("codec_type") == "audio"
    ]

    if not video_streams:
        raise DiagnosticError(
            "The downloaded file has no video stream."
        )

    if not audio_streams:
        raise DiagnosticError(
            "The downloaded file has no audio stream."
        )

    video = video_streams[0]
    audio = audio_streams[0]

    success("FFprobe successfully read the output file.")

    success(
        f"Downloaded resolution: "
        f"{video.get('width')}x{video.get('height')}"
    )

    success(
        f"Video codec: {video.get('codec_name')}"
    )

    success(
        f"Audio codec: {audio.get('codec_name')}"
    )

    success(
        f"Output size: "
        f"{path.stat().st_size / 1048576:.2f} MiB"
    )


def test_actual_download(
    url: str,
    cookie_file: Path,
    folder: Path,
) -> None:

    # Pyrogram expects an event loop during import.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(
            asyncio.new_event_loop()
        )

    from services import variables as config

    # Override only inside this diagnostic process.
    # The original cookies file remains untouched.
    config.COOKIE_FILES["youtube"] = str(cookie_file)

    from handlers.youtube import download_item

    job = {
        "mode": "video",
        "vf": "auto",
        "af": "auto",
        "vq": "0",
        "aq": "0",
        "cancelled": False,
        "progress": 0,
        "running": True,
        "playlist": False,
        "has_playlist": False,
        "url": url,
    }

    folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    print(
        "\nTesting the repository's actual download handler...",
        flush=True,
    )

    print(
        "The test uses maximum available source quality.",
        flush=True,
    )

    try:
        output, title, quality = download_item(
            url,
            folder,
            job,
        )
    except Exception as exc:
        raise DiagnosticError(
            classify_error(exc)
        ) from None

    success("Actual video download completed.")
    success(f"Selected quality: {quality}")

    verify_media(Path(output))


def main() -> int:

    parser = argparse.ArgumentParser(
        description="YouTubeV2 download diagnostics"
    )

    parser.add_argument(
        "url",
        nargs="?",
        help="A YouTube video URL you have permission to download",
    )

    parser.add_argument(
        "--download",
        action="store_true",
        help="Test the actual repository download handler",
    )

    args = parser.parse_args()

    if args.download and not args.url:
        parser.error(
            "--download requires a YouTube video URL."
        )

    print(
        "\n========================================"
        "\nYouTubeV2 Downloader Diagnostics"
        "\n========================================\n",
        flush=True,
    )

    try:
        success(
            f"Python: {sys.version.split()[0]}"
        )

        check_package("yt-dlp")
        check_package("yt-dlp-ejs")

        check_binary("node")
        check_binary("ffmpeg")
        check_binary("ffprobe")

        from services import variables as config

        cookie_source = Path(
            config.COOKIE_FILES["youtube"]
        ).expanduser().resolve()

        with tempfile.TemporaryDirectory(
            prefix="youtube_diagnostic_"
        ) as temporary_directory:

            temp = Path(temporary_directory)

            cookie_copy = validate_cookies(
                cookie_source,
                temp / "cookies.txt",
            )

            if args.url:
                url = validate_url(args.url)

                inspect_video(
                    url,
                    cookie_copy,
                )

                if args.download:
                    test_actual_download(
                        url,
                        cookie_copy,
                        temp / "downloads",
                    )

        print(
            "\n========================================"
            "\nALL REQUESTED CHECKS PASSED"
            "\n========================================\n",
            flush=True,
        )

        return 0

    except DiagnosticError as exc:
        print(
            f"\n[FAILED] {exc}\n",
            file=sys.stderr,
            flush=True,
        )
        return 1

    except Exception as exc:
        print(
            f"\n[FAILED] {classify_error(exc)}\n",
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
