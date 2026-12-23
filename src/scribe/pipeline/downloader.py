"""yt-dlp downloader — runs locally on the devbox.

Ported from run_vast_video_summary.py's remote_shell_script. The "Sign in to
confirm you're not a bot" wall is an IP-reputation soft-ban. Datacenter IPs
get hit hardest, but the devbox's residential IP is no longer immune — it
gets transiently flagged in short windows and then recovers. We mitigate at
three layers: (1) here, by classifying the failure and retrying bot-wall hits
with jittered exponential backoff so we don't hammer inside the same flag
window; (2) at the job level (#312), by accepting a per-job YouTube cookie
blob that lifts age/sign-in/members gates; (3) via an optional bgutil
PO-token provider (#309) — when configured, the provider base URL is
forwarded as ``--extractor-args "youtubepot-bgutilhttp:base_url=…"`` so
yt-dlp's client chain can use PO tokens where they help. yt-dlp's default
player clients always go first; ``settings.ytdlp_player_clients`` appends a
fallback behind them. Web clients use EJS + deno for JS challenges.

Failures are surfaced via :class:`DownloadError` with a typed ``reason``
field so callers (worker, mobile UI #306) can branch on retryable vs
needs-cookies vs permanently-unavailable.

This module only *downloads* the raw audio stream — no ``-x``/ffmpeg
postprocessing. Resampling to 16 kHz mono wav is a separate single ffmpeg
pass (see ffmpeg.py).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from scribe.config import settings
from scribe.obs import metrics
from scribe.pipeline.non_media import non_media_reason
from scribe.pipeline.titles import normalize_title

log = logging.getLogger("scribe.downloader")

# Player clients come from settings.ytdlp_player_clients. Never drop `default`
# from that list: a pin without it (mweb,web_safari,android_vr,web_embedded)
# combined with bgutil PO tokens started drawing deterministic 403s on the
# signed media URL (#430, 2026-08-11, jobs 500/502) while upstream defaults
# downloaded fine — upstream tracks YouTube's client churn faster than a
# hardcoded pin can.
# Bot-wall (transient IP-reputation soft-ban). Tight enough to not collide
# with the age-gate "Sign in to confirm your age" string.
BOTWALL_RE = re.compile(
    r"not a bot|LOGIN_REQUIRED|sign in to confirm you(?:'|’)?re",
    re.IGNORECASE,
)
# Cookie-gated states: explicit sign-in / age-gate / members-only signals.
NEEDS_COOKIES_RE = re.compile(
    r"age[- ]restricted"
    r"|confirm your age"
    r"|inappropriate for some users"
    r"|members[- ]only"
    r"|join this channel"
    r"|sign in to view",
    re.IGNORECASE,
)
# Oversize media (#416): yt-dlp aborts when the target stream exceeds
# --max-filesize. Terminal — retrying or adding cookies cannot shrink the file.
TOO_LARGE_RE = re.compile(r"larger than max-filesize", re.IGNORECASE)
# Transient 403 on the media download itself (observed 2026-08-11, jobs
# 500/502): extraction succeeded, but the signed media URL was rejected by
# the CDN edge. A fresh yt-dlp run re-extracts fresh signed URLs, so this
# retries on the same backoff schedule as the bot wall. Kept narrow — a 403
# during *extraction* still classifies via the walls above.
MEDIA_403_RE = re.compile(
    r"unable to download video data: HTTP Error 403", re.IGNORECASE
)
# Terminal-unavailable states: not retryable, not unlockable with cookies.
UNAVAILABLE_RE = re.compile(
    r"private video"
    r"|video unavailable"
    r"|has been removed"
    r"|removed by the uploader"
    r"|account.*terminated"
    r"|available in your country"
    r"|geo[- ]restricted"
    r"|copyright",
    re.IGNORECASE,
)

# yt-dlp has no extractor for the page and the generic one found no media
# (an app-store listing, an article without embedded video, ...). Terminal.
UNSUPPORTED_URL_RE = re.compile(r"ERROR: Unsupported URL", re.IGNORECASE)
# YouTube rotated its player JS and the EJS challenge solver shipped with the
# installed yt-dlp cannot solve the `n` challenge, so only storyboard images
# are left (jobs 906-915, player b485e332, 2026-11-24..28). Fixed only by a
# yt-dlp/yt-dlp-ejs upgrade, never by a retry.
EXTRACTOR_OUTDATED_RE = re.compile(
    r"n challenge solving failed|challenge solver script distribution|Only images are available for download",
    re.IGNORECASE,
)

# Retry budget for the bot-wall path: MAX_TRIES attempts with sleeps *between*
# them, so three backoff intervals fire — 8s → 16s → 32s (±25% jitter), each
# clamped to MAX_BACKOFF_SECONDS. MAX_TOTAL_BACKOFF_SECONDS is a defensive
# cumulative-sleep ceiling (not reached at the current MAX_TRIES) that keeps a
# stuck flag-window from ever pinning a worker indefinitely.
MAX_TRIES = 4
BASE_BACKOFF_SECONDS = 8.0
MAX_BACKOFF_SECONDS = 90.0
MAX_TOTAL_BACKOFF_SECONDS = 180.0
BACKOFF_JITTER = 0.25

_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/)([0-9A-Za-z_-]{11})")
_NON_KEY_CHARS_RE = re.compile(r"[^a-z0-9_.-]+")
# Public Vimeo page URL: vimeo.com/<id> or, for an unlisted video,
# vimeo.com/<id>/<hash> (#523).
_VIMEO_PAGE_RE = re.compile(
    r"^https?://(?:www\.)?vimeo\.com/(\d+)(?:/([0-9a-f]+))?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_VIMEO_HASH_RE = re.compile(r"[0-9a-f]+", re.IGNORECASE)


def ytdlp_input_url(url: str) -> str:
    """Return the URL to hand to yt-dlp for a submitted `url` (#523).

    yt-dlp's Vimeo extractor has no anonymous client for vimeo.com page URLs
    (the web client requires login, the android client cannot mint a new
    OAuth token), while the player URL of the same video extracts without
    login. The same extractor serves both forms, so the dedup key stays
    ``vimeo:<id>``. Every other URL passes through unchanged.
    """
    match = _VIMEO_PAGE_RE.match(url.strip())
    if match is None:
        return url
    video_id, unlisted_hash = match.groups()
    if unlisted_hash is None:
        # Unlisted share links also come as vimeo.com/<id>?h=<hash>.
        hashes = parse_qs(urlsplit(url.strip()).query).get("h") or [""]
        unlisted_hash = hashes[0] if _VIMEO_HASH_RE.fullmatch(hashes[0]) else None
    player = f"https://player.vimeo.com/video/{video_id}"
    return f"{player}?h={unlisted_hash}" if unlisted_hash else player


# Public reason taxonomy. Stable strings — the mobile UI (#306) branches on these.
REASON_BOTWALL_TRANSIENT = "botwall_transient"
REASON_NEEDS_COOKIES = "needs_cookies"
REASON_UNAVAILABLE = "unavailable"
REASON_OTHER = "other"
# Transient CDN 403 on the media payload (#430) — retried like the bot wall.
REASON_MEDIA_403_TRANSIENT = "media_403_transient"
# Wall-clock timeout on the download stage (#346). Distinct from the
# retryable bot-wall path: a timeout means yt-dlp is stuck on a network read,
# so the process group is killed and the job fails immediately.
REASON_DOWNLOAD_TIMEOUT = "download_timeout"
# Media exceeded the configured --max-filesize ceiling (#416). Terminal — the
# job fails immediately with an actionable size error, no retry.
REASON_TOO_LARGE = "too_large"
# Live-lifecycle states (#437), detected from the metadata probe before any
# media fetch. `stream_live`/`stream_upcoming` fail fast — downloading an
# in-progress stream only hangs until the download budget expires. A
# `post_live` VOD (stream ended, YouTube still processing) gets one download
# attempt; a transient 403/botwall on it becomes `post_live_processing` with
# a resubmit-later message instead of the generic 403 after the retry loop.
REASON_STREAM_LIVE = "stream_live"
REASON_STREAM_UPCOMING = "stream_upcoming"
REASON_POST_LIVE_PROCESSING = "post_live_processing"
# Not a media page yt-dlp can extract (app store, plain article, ...).
REASON_UNSUPPORTED_URL = "unsupported_url"
# YouTube player change the installed yt-dlp cannot follow — needs an upgrade.
REASON_EXTRACTOR_OUTDATED = "extractor_outdated"

_UNSUPPORTED_URL_MESSAGE = (
    "this link does not point to a video or audio Scribe can download (unsupported URL)"
)
_EXTRACTOR_OUTDATED_MESSAGE = (
    "YouTube changed its player and the installed yt-dlp cannot read it yet"
    " — the service needs a yt-dlp update"
)

# Failure classes the _run_ytdlp loop retries with backoff; everything else
# bails on the first attempt.
_TRANSIENT_RETRY_REASONS = frozenset(
    {REASON_BOTWALL_TRANSIENT, REASON_MEDIA_403_TRANSIENT}
)

_POST_LIVE_MESSAGE = (
    "this live stream just ended and YouTube is still processing the recording"
    " — submit the link again in 15-30 minutes"
)
# live_status values that never yield a downloadable recording right now.
_LIVE_GATES = {
    "is_upcoming": (
        REASON_STREAM_UPCOMING,
        "this stream has not started yet — submit the link again after it ends",
    ),
    "is_live": (
        REASON_STREAM_LIVE,
        "this stream is still live — submit the link again after it ends",
    ),
}

# Single-pass yt-dlp markers (#527). `pre_process` runs before `--match-filter`,
# so `SCRIBE_META:` is emitted even when live/upcoming streams are skipped or a
# `post_live` download 403s. `!=?` passes entries where `live_status` is absent
# or null (non-YouTube extractors and direct media URLs).
_META_PREFIX = "SCRIBE_META:"
_FILE_PREFIX = "SCRIBE_FILE:"
_LIVE_MATCH_FILTER = "live_status!=?is_live & live_status!=?is_upcoming"
_META_PRINT_TEMPLATE = (
    f"pre_process:{_META_PREFIX}%(.{{id,extractor_key,extractor,title,duration,"
    "channel,uploader,creator,uploader_id,channel_id,channel_url,uploader_url,live_status})j"
)
_FILE_PRINT_TEMPLATE = f"after_move:{_FILE_PREFIX}%(filepath)s"


class DownloadError(RuntimeError):
    """Raised when the download stage cannot produce audio.

    ``reason`` is one of the ``REASON_*`` constants above and is the contract
    the mobile error surface (#306) branches on.
    """

    def __init__(self, message: str, *, reason: str = REASON_OTHER) -> None:
        super().__init__(message)
        self.reason = reason


def classify_ytdlp_failure(stderr: str) -> str:
    """Map yt-dlp stderr to a stable ``DownloadError.reason``.

    Checked in priority order: ``too_large`` first (a hard size abort that no
    retry/cookie can change), then ``unavailable`` (terminal states that must
    not be retried), then ``needs_cookies`` (gated content where a cookie blob
    would lift the gate), then ``botwall_transient`` (the soft-ban that backoff
    is designed for), else ``other``.
    """
    text = stderr or ""
    if TOO_LARGE_RE.search(text):
        return REASON_TOO_LARGE
    if UNAVAILABLE_RE.search(text):
        return REASON_UNAVAILABLE
    if UNSUPPORTED_URL_RE.search(text):
        return REASON_UNSUPPORTED_URL
    if NEEDS_COOKIES_RE.search(text):
        return REASON_NEEDS_COOKIES
    if BOTWALL_RE.search(text):
        return REASON_BOTWALL_TRANSIENT
    if MEDIA_403_RE.search(text):
        return REASON_MEDIA_403_TRANSIENT
    if EXTRACTOR_OUTDATED_RE.search(text):
        return REASON_EXTRACTOR_OUTDATED
    return REASON_OTHER


def _author_from_info(info: dict) -> tuple[str | None, str | None, str | None, str | None]:
    """Extract (author_name, author_handle, author_url, source_platform) from
    a yt-dlp `--dump-single-json` info dict. Best-effort, no exceptions —
    every field is optional and falls back to None.

    yt-dlp normalises across extractors: `uploader` is the human-readable
    channel name, `uploader_id` is the @-handle / numeric id, `uploader_url`
    is the canonical profile URL, `channel`/`channel_url` are YouTube-only
    overrides. We prefer channel over uploader on YouTube, then uploader.
    """
    extractor = (info.get("extractor_key") or info.get("extractor") or "").lower()
    # Map extractor_key (Youtube/Twitter/Instagram/TikTok/...) to a stable platform slug.
    platform: str | None
    if not extractor:
        platform = None
    elif extractor.startswith("youtube"):
        platform = "youtube"
    elif extractor.startswith("twitter") or extractor == "x":
        platform = "twitter"
    elif extractor.startswith("instagram"):
        platform = "instagram"
    elif extractor.startswith("tiktok"):
        platform = "tiktok"
    elif extractor.startswith("vimeo"):
        platform = "vimeo"
    else:
        platform = extractor

    name = info.get("channel") or info.get("uploader") or info.get("creator") or None
    raw_handle = info.get("uploader_id") or info.get("channel_id") or None
    handle: str | None = None
    if raw_handle:
        h = str(raw_handle).strip()
        # YouTube custom URLs already start with @; numeric channel ids stay raw.
        if h:
            handle = h if h.startswith("@") or platform != "youtube" else f"@{h}" if not h.startswith("UC") else h
    url = info.get("channel_url") or info.get("uploader_url") or None
    return (
        str(name).strip() if name else None,
        handle,
        str(url).strip() if url else None,
        platform,
    )


@dataclass
class DownloadResult:
    audio_path: Path
    title: str
    video_id: str
    duration_seconds: int | None
    author_name: str | None = None
    author_handle: str | None = None
    author_url: str | None = None
    source_platform: str | None = None
    original_title: str | None = None


def parse_youtube_video_id(url: str) -> str | None:
    match = _VIDEO_ID_RE.search(url)
    return match.group(1) if match else None


def extract_video_id(url: str) -> str:
    match = parse_youtube_video_id(url)
    if not match:
        raise DownloadError(f"could not parse a YouTube video id from: {url}")
    return match


def initial_video_key(url: str) -> str:
    # Telegram media references (#417) resolve to a stable telegram:<digest>
    # key so submit-time dedup and the worker's is-telegram dispatch both see a
    # deterministic marker (never a pending: key that would route to yt-dlp).
    stripped = url.strip()
    if stripped.lower().startswith("tg:"):
        file_id = stripped[3:].strip()
        digest = hashlib.sha256(file_id.encode("utf-8")).hexdigest()[:24]
        return f"telegram:{digest}"
    youtube_id = parse_youtube_video_id(url)
    if youtube_id is not None:
        return youtube_id
    digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:24]
    return f"pending:{digest}"


def normalized_video_key(extractor: str | None, media_id: str | None) -> str | None:
    if not media_id:
        return None
    provider = _NON_KEY_CHARS_RE.sub("-", (extractor or "").strip().lower()).strip("-")
    if provider in {"youtube", "youtube-tab", "youtube-playlist"}:
        return media_id
    if not provider:
        return media_id
    return f"{provider}:{media_id}"


def _base_args(
    deno_path: str,
    pot_base_url: str | None = None,
    sleep_requests_seconds: float | None = None,
) -> list[str]:
    if sleep_requests_seconds is None:
        sleep_requests_seconds = settings.download_sleep_requests_s
    args = [
        "yt-dlp",
        "--no-playlist",
        # Freshness is tracked by the version-age gauge and the weekly bump
        # workflow; the 90-day nag only buried the real error in job.error.
        "--no-update",
        "--remote-components", "ejs:github",
        "--js-runtimes", f"deno:{deno_path}",
    ]
    if sleep_requests_seconds and sleep_requests_seconds > 0:
        args += ["--sleep-requests", f"{sleep_requests_seconds:g}"]
    player_clients = settings.ytdlp_player_clients.strip()
    if player_clients:
        args += ["--extractor-args", f"youtube:player_client={player_clients}"]
    if pot_base_url:
        # The bgutil-ytdlp-pot-provider plugin (#309) reads its provider
        # endpoint from this extractor arg; the plugin auto-loads from the
        # site-packages install in pyproject.toml. Multiple --extractor-args
        # are merged client-side by yt-dlp, so this is independent of the
        # youtube:player_client setting above.
        args += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={pot_base_url}"]
    return args


def _backoff_delay(attempt: int) -> float:
    """Jittered exponential backoff for attempt N (1-indexed).

    8s, 16s, 32s, ... clamped to MAX_BACKOFF_SECONDS, with ±BACKOFF_JITTER
    multiplicative jitter so retries from concurrent workers desynchronise.
    """
    base = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** (attempt - 1)))
    jitter = 1.0 + random.uniform(-BACKOFF_JITTER, BACKOFF_JITTER)
    return max(0.0, base * jitter)


def _terminate_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL the yt-dlp process group so deno/EJS/ffmpeg children it spawned
    cannot outlive a timeout (#346). ``start_new_session=True`` makes yt-dlp a
    session/process-group leader, so ``os.killpg`` reaches the whole tree.
    Falls back to killing just the child if the group lookup fails (the
    process already exited) or we lack permission.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def _invoke_ytdlp(
    args: list[str], deadline: float | None
) -> subprocess.CompletedProcess:
    """Run one yt-dlp invocation bounded by ``deadline`` (monotonic seconds).

    When ``deadline`` is ``None`` the call is unbounded (used by tests that
    monkeypatch this helper and by the no-timeout path). On deadline expiry the
    yt-dlp process group is SIGKILLed to avoid orphaned deno/ffmpeg children and
    a :class:`DownloadError` with ``reason=download_timeout`` is raised.
    """
    if deadline is None:
        return subprocess.run(args, capture_output=True, text=True)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DownloadError(
            f"download timed out after {settings.download_timeout_s}s "
            f"(reason={REASON_DOWNLOAD_TIMEOUT})",
            reason=REASON_DOWNLOAD_TIMEOUT,
        )
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        raise DownloadError(
            f"download timed out after {settings.download_timeout_s}s "
            f"(reason={REASON_DOWNLOAD_TIMEOUT})",
            reason=REASON_DOWNLOAD_TIMEOUT,
        ) from None
    return subprocess.CompletedProcess(args, proc.returncode, stdout=out, stderr=err)


def _parse_single_pass_stdout(stdout: str) -> tuple[dict | None, str | None]:
    """Extract the last ``SCRIBE_META:`` JSON dict and ``SCRIBE_FILE:`` path
    from a single-pass yt-dlp invocation's stdout."""
    info: dict | None = None
    filepath: str | None = None
    for line in (stdout or "").splitlines():
        if line.startswith(_META_PREFIX):
            raw = line[len(_META_PREFIX):].strip()
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                info = parsed
        elif line.startswith(_FILE_PREFIX):
            candidate = line[len(_FILE_PREFIX):].strip()
            if candidate:
                filepath = candidate
    return info, filepath


def _run_ytdlp(
    args: list[str], *, deadline: float | None = None, transient_retries: bool = True
) -> subprocess.CompletedProcess:
    """Run yt-dlp; retry transient failures (bot-wall signature, media 403)
    with jittered exponential backoff, capped by ``MAX_TOTAL_BACKOFF_SECONDS``
    of cumulative sleep. Other failures bail immediately and surface a typed
    ``DownloadError.reason``.

    ``deadline`` (monotonic seconds) is a wall-clock budget for the whole
    download stage; a hung yt-dlp subprocess is killed and surfaced as
    ``reason=download_timeout``. Backoff sleeps are skipped once the deadline
    is close so the timeout is honoured even inside the bot-wall retry loop.

    ``transient_retries=False`` disables the backoff loop so every failure
    bails on the first attempt. A ``post_live`` VOD detected in ``pre_process``
    stdout also bails on the first attempt with ``post_live_processing`` (#437:
    YouTube 403s for minutes until processing finishes).
    """
    last: subprocess.CompletedProcess | None = None
    total_slept = 0.0
    # #527: a retried run that recovers leaves no trace in jobs.error, so count
    # retries per reason and the outcome of each retried run.
    retried_reason: str | None = None
    recovered = False
    attempts = 0
    # Logged with each retry and the run outcome so a recovered run can be
    # tied to its job (the worker logs the same URL on claim) and its cost
    # read from the log: counters alone say neither (#527).
    url = args[-1] if args else None
    started = time.monotonic()
    last_attempt_started = started
    try:
        for attempt in range(1, MAX_TRIES + 1):
            attempts = attempt
            last_attempt_started = time.monotonic()
            last = _invoke_ytdlp(args, deadline)
            if last.returncode == 0:
                recovered = True
                return last
            stderr = last.stderr or ""
            reason = classify_ytdlp_failure(stderr)
            meta_info, _ = _parse_single_pass_stdout(last.stdout or "")
            if (
                meta_info is not None
                and meta_info.get("live_status") == "post_live"
                and reason in _TRANSIENT_RETRY_REASONS
            ):
                raise DownloadError(_POST_LIVE_MESSAGE, reason=REASON_POST_LIVE_PROCESSING)
            if not transient_retries or reason not in _TRANSIENT_RETRY_REASONS or attempt >= MAX_TRIES:
                break
            delay = _backoff_delay(attempt)
            if total_slept + delay > MAX_TOTAL_BACKOFF_SECONDS:
                break
            # Don't sleep past the wall-clock deadline; a timeout must fire even
            # mid-backoff. If the next attempt could not start before the deadline,
            # stop retrying and let the loop below raise the typed reason (or, when
            # the deadline already elapsed, the next _invoke_ytdlp raises
            # download_timeout).
            if deadline is not None and time.monotonic() + delay >= deadline:
                break
            if retried_reason is None:
                retried_reason = reason
            # Counted when the backoff starts; see the counter's comment in
            # obs/metrics.py for the exact boundaries.
            metrics.download_transient_retries_total.labels(reason=reason).inc()
            log.warning(
                "download transient retry",
                extra={
                    "url": url,
                    "reason": reason,
                    "attempt": attempt,
                    "attempt_seconds": round(time.monotonic() - last_attempt_started, 2),
                    "backoff_seconds": round(delay, 2),
                },
            )
            time.sleep(delay)
            total_slept += delay
    finally:
        if retried_reason is not None:
            outcome = "recovered" if recovered else "failed"
            metrics.download_transient_runs_total.labels(
                reason=retried_reason, outcome=outcome
            ).inc()
            # added_seconds: failed attempts plus backoff, i.e. what the
            # retries cost before the last attempt started.
            log.log(
                logging.INFO if recovered else logging.WARNING,
                "download transient run",
                extra={
                    "url": url,
                    "reason": retried_reason,
                    "outcome": outcome,
                    "attempts": attempts,
                    "backoff_seconds": round(total_slept, 2),
                    "added_seconds": round(last_attempt_started - started, 2),
                    "total_seconds": round(time.monotonic() - started, 2),
                },
            )
    assert last is not None
    detail = (last.stderr or last.stdout or "")[-2000:]
    reason = classify_ytdlp_failure(last.stderr or "")
    if reason == REASON_UNSUPPORTED_URL:
        raise DownloadError(_UNSUPPORTED_URL_MESSAGE, reason=reason)
    if reason == REASON_EXTRACTOR_OUTDATED:
        detail = detail[-600:]
        raise DownloadError(f"{_EXTRACTOR_OUTDATED_MESSAGE}:\n{detail}", reason=reason)
    raise DownloadError(
        f"video extraction failed (yt-dlp rc={last.returncode}, reason={reason}):\n{detail}",
        reason=reason,
    )


@contextmanager
def _cookies_tempfile(blob: str | None):
    """Materialize the per-job cookie blob into a 0600 temp file for the
    duration of the download stage, then delete it (success or failure).

    Yields ``None`` when no blob is supplied so the caller can use the
    same control flow for the public-only path. The temp path is never
    logged and its contents are never read back by Python — the file
    exists only so yt-dlp can read it via ``--cookies``.
    """
    if blob is None:
        yield None
        return
    fd, path = tempfile.mkstemp(prefix="scribe-cookies-", suffix=".txt")
    try:
        try:
            os.chmod(path, 0o600)
        except OSError:
            os.close(fd)
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(blob)
        yield path
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# web_embedded lists no audio-only streams, only muxed ones. YouTube's
# progressive itag 18 goes before the HLS variants: it is much smaller than the
# 360p one, and unlike `height<=360` it also matches vertical videos.
_FALLBACK_FORMATS = "ba/18/best[height<=360]"


def audio_format_selector(max_abr_kbps: int | None = None) -> str:
    """yt-dlp `-f` selector for the transcription download (#527).

    Prefers the best audio-only stream at or under `max_abr_kbps` (formats
    whose bitrate is unknown still qualify via `<=?`), then the uncapped best
    audio, then a small muxed video for audio-less listings. ``None`` reads
    ``settings.download_audio_max_abr_kbps``; a value <= 0 drops the cap.
    """
    if max_abr_kbps is None:
        max_abr_kbps = settings.download_audio_max_abr_kbps
    if max_abr_kbps and max_abr_kbps > 0:
        return f"ba[abr<=?{int(max_abr_kbps)}]/{_FALLBACK_FORMATS}"
    return _FALLBACK_FORMATS


def download_audio(
    url: str,
    dest_dir: Path,
    *,
    deno_path: str = "deno",
    cookies: str | None = None,
    pot_base_url: str | None = None,
    timeout_seconds: float | None = None,
    max_bytes: int | None = None,
) -> DownloadResult:
    """Download the audio stream of `url` into `dest_dir`, return metadata + path.

    Runs a single-pass yt-dlp invocation (#527) that emits compact metadata in
    `pre_process`, gates live/upcoming streams via `--match-filter` before any
    media fetch (#437), and downloads the raw audio stream without a second
    subprocess startup or re-extraction.

    When ``cookies`` is provided, the blob is written to a 0600 temp
    file and passed to yt-dlp via ``--cookies``. The temp is deleted on the
    way out of this function whether the download succeeded or raised.

    ``pot_base_url`` is forwarded to the bgutil-ytdlp-pot-provider plugin
    (#309) as ``--extractor-args "youtubepot-bgutilhttp:base_url=…"``. When
    empty/``None`` the integration is silently disabled and yt-dlp behaves
    as it did before the plugin was installed.

    ``timeout_seconds`` bounds the *whole* download stage wall-clock time
    (#346). ``None`` falls back to ``settings.download_timeout_s``; a value
    <= 0 disables the timeout (used only by tests/canary paths that need the
    legacy unbounded behaviour). On expiry the yt-dlp process group is
    SIGKILLed (no orphan) and ``DownloadError(reason=download_timeout)`` is
    raised so the job error + metrics surface it like any other download
    failure.

    ``max_bytes`` caps the size of the fetched media (#416): it is passed to
    yt-dlp as ``--max-filesize`` so an oversize direct-media URL (or any
    extractor) is aborted instead of filling the scratch disk. ``None`` falls
    back to ``settings.download_max_bytes``; a value <= 0 disables the cap
    (tests/canary only). An oversize abort surfaces as
    ``DownloadError(reason=too_large)`` with an actionable message.
    """
    non_media = non_media_reason(url)
    if non_media is not None:
        raise DownloadError(non_media, reason=REASON_UNSUPPORTED_URL)
    dest_dir.mkdir(parents=True, exist_ok=True)
    if timeout_seconds is None:
        timeout_seconds = float(settings.download_timeout_s)
    if max_bytes is None:
        max_bytes = settings.download_max_bytes
    size_args = ["--max-filesize", str(max_bytes)] if max_bytes and max_bytes > 0 else []
    deadline = (
        time.monotonic() + timeout_seconds if timeout_seconds and timeout_seconds > 0 else None
    )
    base = _base_args(deno_path, pot_base_url=pot_base_url)
    fetch_url = ytdlp_input_url(url)
    out_tmpl = str(dest_dir / "%(id)s.%(ext)s")

    with _cookies_tempfile(cookies) as cookies_path:
        cookie_args = ["--cookies", cookies_path] if cookies_path is not None else []
        # Single-pass extraction + raw audio download (no -x / ffmpeg;
        # ffmpeg.py resamples). SABR-throttled videos are served as thousands
        # of tiny fragments at ~150 KiB/s per connection (#433); parallel
        # fragment fetches restore usable throughput (measured 4.2x) and are a
        # no-op for direct URLs. `--no-simulate` overrides `--print`'s implicit
        # simulate mode; `--no-quiet --no-progress` keeps `--max-filesize`
        # notices visible without progress-bar spam.
        download_args = [
            *base, *cookie_args, *size_args,
            "--no-simulate", "--no-quiet", "--no-progress",
            "--match-filter", _LIVE_MATCH_FILTER,
            "--concurrent-fragments", "4",
            "-f", audio_format_selector(),
            "-o", out_tmpl,
            "--print", _META_PRINT_TEMPLATE,
            "--print", _FILE_PRINT_TEMPLATE,
            fetch_url,
        ]
        dl = _run_ytdlp(download_args, deadline=deadline)
        info, filepath = _parse_single_pass_stdout(dl.stdout)
        if info is None:
            raise DownloadError("video extraction failed: yt-dlp returned invalid metadata")

        # Live-lifecycle gate (#437). `--match-filter` already prevented any
        # media fetch for `is_upcoming`/`is_live`; surface the typed error now.
        live_status = info.get("live_status")
        if live_status in _LIVE_GATES:
            gate_reason, gate_message = _LIVE_GATES[live_status]
            raise DownloadError(gate_message, reason=gate_reason)

        # yt-dlp may abort an oversize download with rc=0, emitting the
        # max-filesize notice and printing no filepath (#416). Guard the
        # missing-filepath case and surface a typed too_large error instead of
        # a generic failure so the size limit fails with an actionable reason.
        if not filepath:
            if TOO_LARGE_RE.search(dl.stderr or "") or TOO_LARGE_RE.search(dl.stdout or ""):
                raise DownloadError(
                    f"media exceeds the {max_bytes} byte download limit",
                    reason=REASON_TOO_LARGE,
                )
            raise DownloadError("yt-dlp produced no output file")
        audio_path = Path(filepath)
        if not audio_path.is_file():
            raise DownloadError(f"yt-dlp reported {audio_path} but the file is missing")

        video_id = normalized_video_key(info.get("extractor_key"), info.get("id")) or initial_video_key(url)
        raw_title = info.get("title") or url
        author_name, author_handle, author_url, source_platform = _author_from_info(info)
        title, _ = normalize_title(raw_title, author=author_name, platform=source_platform, source_url=url)
        duration = info.get("duration")
        try:
            duration_seconds: int | None = int(float(duration))
        except (ValueError, TypeError):
            duration_seconds = None

        return DownloadResult(
            audio_path=audio_path,
            title=title,
            original_title=raw_title if raw_title != title else None,
            video_id=video_id,
            duration_seconds=duration_seconds,
            author_name=author_name,
            author_handle=author_handle,
            author_url=author_url,
            source_platform=source_platform,
        )
