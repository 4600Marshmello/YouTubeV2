FROM node:22-bookworm-slim AS node_runtime

FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# System dependencies
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        libstdc++6 \
        libatomic1 \
        gcc \
        libc6-dev \
    && rm -rf /var/lib/apt/lists/*

# JavaScript runtime required by yt-dlp
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node

# Verify executables
RUN node --version \
    && node -e "if (Number(process.versions.node.split('.')[0]) < 22) process.exit(1)" \
    && ffmpeg -version \
    && ffprobe -version

WORKDIR /app

COPY requirements.txt /app/requirements.txt

RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check

# Verify yt-dlp and compatible EJS dependency
RUN python -c "from importlib.metadata import version; print('yt-dlp:', version('yt-dlp')); print('yt-dlp-ejs:', version('yt-dlp-ejs'))"

RUN python -m yt_dlp --version

COPY . /app

RUN mkdir -p /app/downloads /app/thumbnails

# Detect Python syntax failures during deployment
RUN python -m compileall -q \
    /app/bot.py \
    /app/handlers \
    /app/services \
    /app/controls

EXPOSE 8080

CMD ["python", "-u", "bot.py"]
