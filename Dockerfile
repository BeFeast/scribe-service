# syntax=docker/dockerfile:1.29
# scribe — YouTube download + ffmpeg + codex summary + HTTP API/web UI.
# Vast GPU whisper transcription happens out-of-process; this image only
# needs the local-pipeline tools (yt-dlp, ffmpeg, deno for EJS, codex CLI)
# plus the scribe Python package.

FROM oven/bun:1.4.5 AS spa-builder

WORKDIR /app/web/spa
COPY web/spa/package.json web/spa/bun.lock ./
RUN bun install --frozen-lockfile
COPY web/spa ./
RUN bun run build


# When updating the Python base or uv image below, run
# `docker buildx imagetools inspect <image:tag>` and copy the top-level
# index digest. Verify that it includes linux/amd64 and linux/arm64.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/usr/local/bin:${PATH}" \
    UV_LINK_MODE=copy \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    SCRIBE_TEMP_DIR=/data/tmp \
    HOME=/home/scribe \
    SCRIBE_CODEX_BIN=codex

# System deps:
#  - ffmpeg: local audio normalisation (16k mono WAV) before shipping to Vast
#  - openssh-client: scp/ssh into the Vast instance for transcription
#  - ca-certificates, curl, unzip, gnupg: for installing deno + node + codex
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates curl unzip gnupg openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Node 20 (for codex CLI) + deno (yt-dlp player JS extractor).
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- -y \
    && deno --version

# codex CLI — pinned to the version used during MVP development.
RUN npm install -g --no-audit --no-fund @openai/codex@0.130.0 \
    && codex --version

# Python deps — install in two passes so the lockfile layer is cached even
# when only application source changes.
COPY --from=ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 /uv /uvx /usr/local/bin/
WORKDIR /app
COPY pyproject.toml ./
COPY uv.lock* ./
RUN uv sync --frozen --no-install-project 2>/dev/null \
    || uv sync --no-install-project

COPY src ./src
COPY --from=spa-builder /app/src/scribe/web/static/spa ./src/scribe/web/static/spa
COPY migrations ./migrations
COPY alembic.ini ./alembic.ini
COPY docker/entrypoint.sh ./docker/entrypoint.sh
RUN uv sync --frozen 2>/dev/null || uv sync

# scribe expects SCRIBE_TEMP_DIR (default /data/tmp) to exist. The compose
# file mounts a volume here so big audio files don't fill the container fs.
RUN mkdir -p /data/tmp && chmod +x /app/docker/entrypoint.sh

# Non-root runtime (#348): create a fixed-UID system user and chown the
# writable paths so a compromised app cannot run as root inside the
# container. UID/GID 1001 is stable so host volume mounts (codex auth,
# scratch) can be chowned consistently on the deploy host.
RUN groupadd --system --gid 1001 scribe \
    && useradd --system --uid 1001 --gid scribe --no-create-home \
        --home-dir /home/scribe --shell /usr/sbin/nologin scribe \
    && mkdir -p /home/scribe/.codex \
    && chown -R scribe:scribe /app /home/scribe /data/tmp

USER scribe

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://localhost:8000/healthz || exit 1
ENTRYPOINT ["/app/docker/entrypoint.sh"]
# --no-proxy-headers: uvicorn must not rewrite the client address from
# X-Forwarded-For; scribe resolves it in one place (SCRIBE_TRUSTED_PROXIES).
CMD ["uv", "run", "uvicorn", "scribe.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
