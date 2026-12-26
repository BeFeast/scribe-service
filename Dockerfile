# syntax=docker/dockerfile:1.29
# scribe — YouTube download + ffmpeg + codex summary + HTTP API/web UI.
# Vast GPU whisper transcription happens out-of-process; this image only
# needs the local-pipeline tools (yt-dlp, ffmpeg, deno for EJS, codex CLI)
# plus the scribe Python package.

FROM oven/bun:1.5.0 AS spa-builder

WORKDIR /app/web/spa
COPY web/spa/package.json web/spa/bun.lock ./
RUN bun install --frozen-lockfile
COPY web/spa ./
RUN bun run build


# When updating the Python base, Node, deno or uv image below, run
# `docker buildx imagetools inspect <image:tag>` and copy the top-level
# index digest. Verify that it includes linux/amd64 and linux/arm64.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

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
#  - ca-certificates: TLS roots for outbound HTTPS
#  - curl: container HEALTHCHECK
#  - libatomic1: libatomic.so.1, required by the Node 26 binary copied below
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates curl openssh-client libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Node LTS (for codex CLI), copied from the official image so the version is
# pinned and dependency checks can see it.
COPY --from=node:26.15.1-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214 /usr/local/bin/node /usr/local/bin/node
COPY --from=node:26.15.1-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214 /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && node --version && npm --version

# deno (yt-dlp player JS extractor), copied from the official binary-only image
# so the version is pinned and dependency checks can see it.
COPY --from=denoland/deno:bin-2.9.10@sha256:dcadea25f8b10026c9242f00d966e51563ef3adaee5d25cc9d2ae416835980c6 /deno /usr/local/bin/deno
RUN deno --version

# codex CLI — pinned; the summarizer depends on its exec flags and error wording.
RUN npm install -g --no-audit --no-fund @openai/codex@0.180.0 \
    && codex --version

# Python deps — install in two passes so the lockfile layer is cached even
# when only application source changes.
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /usr/local/bin/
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
