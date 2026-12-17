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
        curl \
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

# Cloudflare WARP in user space: wgcf (free account + WireGuard profile) and wireproxy
# (WireGuard as a local SOCKS5 proxy, no root / TUN / NET_ADMIN). A failed download only
# disables WARP, it never breaks the build.
ARG TARGETARCH
ARG WGCF_VERSION=2.3.1
ARG WIREPROXY_VERSION=1.1.3
RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in amd64|arm64) ;; *) arch=amd64 ;; esac; \
    if curl -fsSL --connect-timeout 20 --max-time 300 --retry 4 --retry-delay 3 --retry-all-errors -o /usr/local/bin/wgcf \
        "https://github.com/ViRb3/wgcf/releases/download/v${WGCF_VERSION}/wgcf_${WGCF_VERSION}_linux_${arch}"; then \
        chmod 755 /usr/local/bin/wgcf; \
    else \
        rm -f /usr/local/bin/wgcf; echo "WARNING: wgcf download failed"; \
    fi; \
    if curl -fsSL --connect-timeout 20 --max-time 300 --retry 4 --retry-delay 3 --retry-all-errors -o /tmp/wireproxy.tar.gz \
        "https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/wireproxy_linux_${arch}.tar.gz" \
        && tar -xzf /tmp/wireproxy.tar.gz -C /usr/local/bin wireproxy; then \
        chmod 755 /usr/local/bin/wireproxy; \
    else \
        rm -f /usr/local/bin/wireproxy; echo "WARNING: wireproxy download failed"; \
    fi; \
    rm -f /tmp/wireproxy.tar.gz; \
    (wgcf --help >/dev/null 2>&1 && echo "wgcf OK") || echo "WARNING: wgcf unavailable"; \
    (wireproxy --version 2>/dev/null || echo "WARNING: wireproxy unavailable")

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
