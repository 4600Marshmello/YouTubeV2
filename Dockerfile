# ============================================================
# YouTubeV2 Telegram Downloader Bot
# Python 3.11 + Node.js 22 + FFmpeg + yt-dlp EJS
# ============================================================

FROM node:22-bookworm-slim AS node_runtime

FROM python:3.11-slim-bookworm

# ------------------------------------------------------------
# Python environment
# ------------------------------------------------------------

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ------------------------------------------------------------
# System dependencies
# ------------------------------------------------------------

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        libstdc++6 \
        libatomic1 \
        gcc \
        libc6-dev \
    && rm -rf /var/lib/apt/lists/*

# ------------------------------------------------------------
# JavaScript runtime for yt-dlp
# ------------------------------------------------------------

COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node

# Verify Node.js installation and minimum version
RUN node --version \
    && node -e "if (Number(process.versions.node.split('.')[0]) < 22) process.exit(1)"

# Verify FFmpeg and FFprobe
RUN ffmpeg -version \
    && ffprobe -version

# ------------------------------------------------------------
# Application directory
# ------------------------------------------------------------

WORKDIR /app

# ------------------------------------------------------------
# Python dependencies
# ------------------------------------------------------------

COPY requirements.txt /app/requirements.txt

RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install --no-cache-dir \
        -r /app/requirements.txt \
    && python -m pip check

# ------------------------------------------------------------
# Verify YouTube downloader dependencies
# ------------------------------------------------------------

RUN python -c "from importlib.metadata import version; \
print('yt-dlp version:', version('yt-dlp')); \
print('yt-dlp-ejs version:', version('yt-dlp-ejs'))"

RUN python -c "import yt_dlp; import yt_dlp_ejs; \
print('YouTube downloader dependencies loaded successfully')"

RUN python -m yt_dlp --version

# ------------------------------------------------------------
# Application source
# ------------------------------------------------------------

COPY . /app

# ------------------------------------------------------------
# Required directories
# ------------------------------------------------------------

RUN mkdir -p \
    /app/downloads \
    /app/thumbnails

# ------------------------------------------------------------
# Validate Python source syntax
# ------------------------------------------------------------

RUN python -m compileall -q \
    /app/bot.py \
    /app/handlers \
    /app/services \
    /app/controls

# ------------------------------------------------------------
# Health server
# ------------------------------------------------------------

EXPOSE 8080

# ------------------------------------------------------------
# Start Telegram bot
# ------------------------------------------------------------

CMD ["python", "-u", "bot.py"]
