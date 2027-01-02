"""HTTP API — submit jobs, poll status, browse transcripts, ops endpoints.

GET /transcripts/{id} returns JSON for API consumers and redirects browser
HTML requests to the SPA detail route. The raw .md endpoints, admin
re-summarize + retry endpoints, and ops endpoints live here too.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import html
import importlib.metadata
import json
import logging
import math
import re
import secrets
import time
from collections.abc import Iterator
from html.parser import HTMLParser
from urllib.parse import quote, urlparse

import markdown as md
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import any_, func, or_, select, text, update
from sqlalchemy.orm import Session

from scribe.api import ai_share, cookie_jar
from scribe.api.auth import (
    Actor,
    OwnerIdentity,
    current_actor,
    current_owner,
    default_owner,
    forwarded_proto,
    is_trusted_lan_request,
    lan_request_proxy_safe,
    new_extension_token,
    token_hash,
)
from scribe.api.preflight import match_url
from scribe.api.schemas import (
    SUMMARY_PROMPT_MAX_CHARS,
    ActiveJobsResponse,
    ActiveJobView,
    AuthConfigResponse,
    BackupSnapshot,
    ConfigEntry,
    ConfigResponse,
    CookieValidationError,
    CurrentUserView,
    ExtensionTokenCreate,
    ExtensionTokenView,
    FailedJobView,
    JobCreate,
    JobHistoryResponse,
    JobHistoryRow,
    JobQuote,
    JobStageView,
    JobView,
    LibraryResponse,
    LibraryRow,
    MachineBearerRotateView,
    OpsSnapshot,
    PreflightResponse,
    PromptActiveWrite,
    PromptDryRunCreate,
    PromptDryRunView,
    PromptListView,
    PromptVersionView,
    PromptWrite,
    RecentFailureSnapshot,
    RecentFailuresResponse,
    ShareLinkCreate,
    ShareLinkCreated,
    ShareLinkView,
    SystemSnapshot,
    TranscriptBrief,
    TranscriptFull,
    TranscriptSegment,
    TranscriptSegments,
    UserAdminCreate,
    UserAdminRoleUpdate,
    UserAdminView,
    WorkerPoolSnapshot,
    validate_youtube_cookies,
)
from scribe.api.tokens import rotate_machine_bearer_token
from scribe.config import (
    RUNTIME_CONFIG,
    parse_runtime_config_value,
    serialize_runtime_config_value,
    settings,
)
from scribe.db.models import (
    ACCEPTANCE_JOB_SOURCE,
    AppConfig,
    ExtensionToken,
    Job,
    JobStageEvent,
    JobStatus,
    Owner,
    ShareTargetKind,
    Transcript,
    TranscriptShareLink,
    User,
)
from scribe.db.query import escape_like, recovery_needs_transcription
from scribe.db.session import SessionLocal
from scribe.db.titles import normalize_transcript_title
from scribe.obs import metrics
from scribe.obs import ops as ops_helpers
from scribe.obs.correlation import request_correlation_id
from scribe.obs.live_logs import job_log_buffer
from scribe.pipeline import ffmpeg, media_store, prompts, summarizer, transcribe_providers, uploads
from scribe.pipeline.downloader import initial_video_key, parse_youtube_video_id
from scribe.pipeline.frontmatter_inject import inject_author_frontmatter
from scribe.pipeline.segments import segments_for_api, speaker_count
from scribe.source_links import source_link_for_url
from scribe.worker import wakeup

_SHARE_HTML_TAGS = {
    "a",
    "blockquote",
    "br",
    "code",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "li",
    "ol",
    "p",
    "pre",
    "strong",
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tr",
    "ul",
}
_SHARE_HTML_ATTRS = {"a": {"href", "title"}}
_SHARE_URL_SCHEMES = {"", "http", "https", "mailto"}


class _ShareHtmlSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._append_start_tag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _SHARE_HTML_TAGS:
            return
        if tag in {"br", "hr"}:
            self._append_start_tag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SHARE_HTML_TAGS and tag not in {"br", "hr"}:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self.parts.append(html.escape(data))

    def _append_start_tag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _SHARE_HTML_TAGS:
            return
        clean_attrs = []
        allowed_attrs = _SHARE_HTML_ATTRS.get(tag, set())
        for name, value in attrs:
            if name not in allowed_attrs or value is None:
                continue
            if name == "href" and urlparse(value).scheme.lower() not in _SHARE_URL_SCHEMES:
                continue
            clean_attrs.append(f' {name}="{html.escape(value, quote=True)}"')
        self.parts.append(f"<{tag}{''.join(clean_attrs)}>")


def _sanitize_share_html(value: str) -> str:
    sanitizer = _ShareHtmlSanitizer()
    sanitizer.feed(value)
    sanitizer.close()
    return "".join(sanitizer.parts)


router = APIRouter()
log = logging.getLogger("scribe.api")
_AUTH = HTTPBearer(auto_error=False)

# Postgres advisory-lock key used to serialise the daily-spend-cap check.
# Arbitrary 8-byte int derived from the literal so it's stable across deploys.
_CAP_LOCK_KEY = 0x5C8B_E5F3_A402_C0A8

_ACTIVE = (
    JobStatus.queued,
    JobStatus.downloading,
    JobStatus.transcribing,
    JobStatus.summarizing,
)
_PIPELINE_STAGES = (
    JobStatus.queued.value,
    JobStatus.downloading.value,
    JobStatus.transcribing.value,
    JobStatus.summarizing.value,
    JobStatus.done.value,
)
_STATUS_ORDER = {stage: idx for idx, stage in enumerate(_PIPELINE_STAGES)}
_TERMINAL = (JobStatus.done, JobStatus.failed)


def get_session() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def require_actor(
    request: Request,
    session: Session = Depends(get_session),
    credentials: HTTPAuthorizationCredentials | None = Depends(_AUTH),
) -> Actor:
    return current_actor(request, session, credentials)


def require_admin_actor(actor: Actor = Depends(require_actor)) -> Actor:
    if not actor.is_admin:
        raise HTTPException(status_code=403, detail="admin role required")
    return actor


def require_operator_auth(
    request: Request,
    session: Session = Depends(get_session),
) -> Actor:
    """Authorize an existing admin while retaining the operator LAN fallback."""
    return require_admin_actor(current_actor(request, session, for_operator=True))


def _summary_state(t: Transcript) -> str:
    """A saved transcript is not evidence that its summary failed."""
    if t.summary_md is not None:
        return "ready"
    job = t.job
    if job is None:
        return "unavailable"
    if not job.summarize:
        return "not_requested"
    if job.status in _ACTIVE:
        return "generating"
    if job.status == JobStatus.failed:
        return "failed"
    return "unavailable"


def _brief(t: Transcript) -> TranscriptBrief:
    source_link = source_link_for_url(t.job.url if t.job else None)
    return TranscriptBrief(
        summary_state=_summary_state(t),
        id=t.id, video_id=t.video_id, title=t.title, tags=t.tags,
        duration_seconds=t.duration_seconds, lang=t.lang,
        summary_shortlink=t.summary_shortlink, transcript_shortlink=t.transcript_shortlink,
        source_url=source_link.url if source_link else None,
        source_label=source_link.label if source_link else None,
        author_name=t.author_name,
        author_handle=t.author_handle,
        author_url=t.author_url,
        source_platform=t.source_platform,
        created_at=t.created_at,
    )


def _source_fields(url: str) -> dict[str, str | None]:
    source_link = source_link_for_url(url)
    return {
        "source_url": source_link.url if source_link else None,
        "source_label": source_link.label if source_link else None,
    }


def _full(t: Transcript) -> TranscriptFull:
    source_link = source_link_for_url(t.job.url if t.job else None)
    return TranscriptFull(
        summary_state=_summary_state(t),
        id=t.id,
        video_id=t.video_id,
        title=t.title,
        tags=t.tags,
        duration_seconds=t.duration_seconds,
        lang=t.lang,
        summary_shortlink=t.summary_shortlink,
        transcript_shortlink=t.transcript_shortlink,
        source_url=source_link.url if source_link else None,
        source_label=source_link.label if source_link else None,
        author_name=t.author_name,
        author_handle=t.author_handle,
        author_url=t.author_url,
        source_platform=t.source_platform,
        created_at=t.created_at,
        job_id=t.job_id,
        transcript_excerpt=_transcript_excerpt(t),
        original_title=t.original_title,
        summary_md=t.summary_md,
        vast_cost=t.vast_cost,
        transcribe_provider=t.transcribe_provider,
        transcribe_credits=t.transcribe_credits,
        has_timestamps=bool(t.transcript_segments),
        speaker_count=speaker_count(t.transcript_segments),
        media_available=t.media_object_key is not None,
        media_content_type=t.media_content_type,
        media_size_bytes=t.media_size_bytes,
        media_error=t.media_error,
    )


def _transcript_excerpt(t: Transcript, limit: int = 500) -> str:
    """Short preview of the transcript body for the detail JSON (#384).

    The detail page must load fast regardless of transcript length, so the
    full text is download-only via GET /transcripts/:id/transcript.md and only
    a capped preview ships in the JSON payload. The rendered "# Title /
    ## Metadata" header is dropped so the preview shows the spoken text.
    """
    body = t.transcript_md or ""
    marker = "## Transcript"
    idx = body.find(marker)
    if idx != -1:
        body = body[idx + len(marker) :]
    body = body.strip()
    if len(body) <= limit:
        return body
    word_end = body.rfind(" ", 0, limit + 1)
    cut = word_end if word_end > 0 else limit
    return body[:cut].rstrip() + "…"


def _share_token_hash(token: str) -> str:
    return token_hash(token)


_LOCALHOST_PUBLIC_BASE_URL = "http://localhost:8000"
_SHARE_SUFFIX_MEDIA_TYPES = {
    "": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def _share_base(request: Request | None = None) -> str:
    """Public origin for share URLs, without a trailing slash.

    `settings.public_base_url`, unless it is still the localhost default and a
    request is at hand, in which case the request's own base URL is used so
    dev and test links point at the server that minted them. Behind a
    TLS-terminating proxy that base is plain ``http``; the scheme a declared
    proxy reports in X-Forwarded-Proto replaces it, so bearer-token links are
    not downgraded. Production should set `public_base_url` explicitly.
    """
    base = settings.public_base_url.rstrip("/")
    if request is not None and base == _LOCALHOST_PUBLIC_BASE_URL:
        request_base = request.base_url
        proto = forwarded_proto(request)
        if proto is not None:
            request_base = request_base.replace(scheme=proto)
        base = str(request_base).rstrip("/")
    return base


def _share_url(token: str, request: Request | None = None) -> str:
    return f"{_share_base(request)}/share/{token}"


def _share_link_view(
    link: TranscriptShareLink,
    *,
    token: str | None = None,
    request: Request | None = None,
) -> ShareLinkView:
    base = dict(
        id=link.id,
        transcript_id=link.transcript_id,
        target_kind=link.target_kind.value,
        created_by=link.created_by,
        created_at=link.created_at,
        expires_at=link.expires_at,
        revoked_at=link.revoked_at,
        label=link.label,
        recipient_note=link.recipient_note,
        token_hint=link.token_hint,
        access_count=link.access_count or 0,
        last_accessed_at=link.last_accessed_at,
    )
    if token is None:
        return ShareLinkView(**base)
    share_url = _share_url(token, request)
    share_url_md = f"{share_url}.md" if link.target_kind == ShareTargetKind.ai_transcript else None
    return ShareLinkCreated(**base, token=token, share_url=share_url, share_url_md=share_url_md)


def _share_created_by(actor: Actor) -> str:
    if actor.subject:
        return actor.subject
    if actor.owner_id is not None:
        return f"owner:{actor.owner_id}"
    return actor.kind


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _clean_summary_excerpt_text(summary_md: str | None) -> str:
    body = summary_md or ""
    body = re.sub(r"^---\s*\n.*?\n---\s*", "", body, flags=re.DOTALL)
    body = re.sub(r"^#+\s*", "", body, flags=re.MULTILINE)
    body = re.sub(r"[*_`]+", "", body)
    return re.sub(r"\s+", " ", body).strip()


def _sentence_boundary_excerpt(summary_md: str | None, limit: int = 240) -> str:
    body = _clean_summary_excerpt_text(summary_md)
    if len(body) <= limit:
        return body

    sentence_end = None
    for match in re.finditer(r"[.!?。！？…](?=\s|$)", body):
        if match.end() <= limit:
            sentence_end = match.end()
        else:
            break
    if sentence_end is not None:
        return body[:sentence_end].strip()

    word_end = body.rfind(" ", 0, limit + 1)
    if word_end > 0:
        return body[:word_end].rstrip(" ,;:–-")
    return body


def _summary_excerpt(t: Transcript, limit: int = 240) -> str:
    if t.short_description:
        cleaned = re.sub(r"\s+", " ", t.short_description).strip()
        if len(cleaned) <= limit:
            return cleaned
        return _sentence_boundary_excerpt(cleaned, limit=limit)
    return _sentence_boundary_excerpt(t.summary_md, limit=limit)


def _library_row(t: Transcript) -> LibraryRow:
    return LibraryRow(
        summary_state=_summary_state(t),
        id=t.id,
        video_id=t.video_id,
        title=t.title,
        tags=t.tags,
        lang=t.lang,
        duration_seconds=t.duration_seconds,
        vast_cost=t.vast_cost,
        created_at=t.created_at,
        summary_shortlink=t.summary_shortlink,
        transcript_shortlink=t.transcript_shortlink,
        original_title=t.original_title,
        **_source_fields(t.job.url if t.job else ""),
        summary_excerpt=_summary_excerpt(t),
        is_partial=t.summary_md is None,
    )


def _owner_filter(stmt, model, owner: OwnerIdentity | None):
    if owner is None:
        return stmt
    return stmt.where(model.owner_subject == owner.subject)


def _actor_filter(stmt, model, actor: Actor):
    if actor.kind == "machine" and actor.subject is not None:
        return stmt.where(model.owner_subject == actor.subject)
    if actor.is_admin:
        return stmt
    if actor.owner_id is not None:
        if actor.subject is not None:
            return stmt.where(or_(model.owner_id == actor.owner_id, model.owner_subject == actor.subject))
        return stmt.where(model.owner_id == actor.owner_id)
    if actor.subject is not None:
        return stmt.where(model.owner_subject == actor.subject)
    raise HTTPException(status_code=403, detail="owner-scoped access requires a user account")


def _require_owned_job(session: Session, job_id: int, actor: Actor) -> Job:
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    if actor.is_admin:
        return job
    if actor.owner_id is not None and job.owner_id == actor.owner_id:
        return job
    if actor.subject is not None and job.owner_subject == actor.subject:
        return job
    raise HTTPException(status_code=404, detail=f"job {job_id} not found")


def _latest_done_transcript(session: Session, video_id: str, owner: OwnerIdentity | None = None) -> Transcript | None:
    """A transcript counts as 'done' only when summary_md is non-NULL.
    Partial transcripts (whisper succeeded, summary failed) are intentionally
    excluded from dedup so the next /jobs submission triggers a re-summarize."""
    return session.scalar(
        select(Transcript)
        .where(Transcript.video_id == video_id, Transcript.summary_md.is_not(None))
        .where(Transcript.owner_subject == owner.subject if owner else True)
        .order_by(Transcript.id.desc())
    )


def render_job_view(session: Session, job: Job) -> JobView:
    """Build the same JSON GET /jobs/<id> returns. Shared with the worker
    so webhook payloads stay in lockstep with what consumers see."""
    if job.acceptance_run_id is not None:
        transcript = session.scalar(select(Transcript).where(
            Transcript.job_id == job.id, Transcript.acceptance_run_id == job.acceptance_run_id,
        ))
    else:
        transcript = _latest_transcript_for_video(session, job.video_id, job.owner_subject)
    events = _job_stage_events(session, [job.id]).get(job.id, {})
    now = dt.datetime.now(dt.UTC)
    return JobView(
        job_id=job.id, url=job.url, video_id=job.video_id, status=job.status.value,
        title=job.title or (transcript.title if transcript else None),
        **_source_fields(job.url),
        error=job.error, callback_url=job.callback_url,
        correlation_id=job.correlation_id,
        transcript=_brief(transcript) if transcript else None,
        started_at=events.get(JobStatus.queued.value, None).started_at
        if JobStatus.queued.value in events
        else job.created_at,
        elapsed_s=max(0, int((now - job.created_at).total_seconds())),
        stages=_stage_views(job, events),
        not_before=job.not_before if job.status == JobStatus.queued else None,
    )


def _latest_transcript_for_video(session: Session, video_id: str, owner_subject: str | None = None) -> Transcript | None:
    stmt = select(Transcript).where(Transcript.video_id == video_id, Transcript.acceptance_run_id.is_(None))
    if owner_subject:
        stmt = stmt.where(Transcript.owner_subject == owner_subject)
    return session.scalar(
        stmt.order_by(Transcript.id.desc())
    )


def _vast_spend_usd_since(session: Session, since: dt.datetime) -> float:
    """Sum of transcripts.vast_cost since the given timestamp. Skips NULL
    (warm-pool / mock runs that did not pay Vast)."""
    total = session.scalar(
        select(func.coalesce(func.sum(Transcript.vast_cost), 0.0))
        .where(Transcript.created_at >= since, Transcript.vast_cost.is_not(None))
    )
    return float(total or 0.0)


def _vast_spend_usd_between(session: Session, since: dt.datetime, until: dt.datetime) -> float:
    total = session.scalar(
        select(func.coalesce(func.sum(Transcript.vast_cost), 0.0))
        .where(
            Transcript.created_at >= since,
            Transcript.created_at < until,
            Transcript.vast_cost.is_not(None),
        )
    )
    return float(total or 0.0)


def _recent_vast_spend_usd(session: Session, hours: int = 24) -> float:
    """Convenience wrapper — rolling N-hour spend."""
    return _vast_spend_usd_since(session, dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours))


def record_job_stage_start(session: Session, job: Job, stage: JobStatus) -> None:
    """Create a stage event if it does not already exist for this job/stage."""
    if stage.value not in _STATUS_ORDER:
        return
    existing = session.scalar(
        select(JobStageEvent).where(
            JobStageEvent.job_id == job.id,
            JobStageEvent.stage == stage.value,
        )
    )
    if existing is None:
        session.add(JobStageEvent(job_id=job.id, stage=stage.value, started_at=dt.datetime.now(dt.UTC)))


def transition_job_status(session: Session, job: Job, status: JobStatus) -> None:
    """Update Job.status and persist stage timing edges."""
    now = dt.datetime.now(dt.UTC)
    old_status = job.status
    if old_status == status:
        job.updated_at = now
        session.commit()
        return

    if old_status.value in _STATUS_ORDER:
        current = session.scalar(
            select(JobStageEvent)
            .where(
                JobStageEvent.job_id == job.id,
                JobStageEvent.stage == old_status.value,
                JobStageEvent.finished_at.is_(None),
            )
            .order_by(JobStageEvent.started_at.desc())
        )
        if current is None:
            current = session.scalar(
                select(JobStageEvent)
                .where(
                    JobStageEvent.job_id == job.id,
                    JobStageEvent.stage == old_status.value,
                )
                .order_by(JobStageEvent.started_at.desc())
            )
        if current is None:
            current = JobStageEvent(job_id=job.id, stage=old_status.value, started_at=job.created_at)
            session.add(current)
        if current.finished_at is None:
            current.finished_at = now

    job.status = status
    if status.value in _STATUS_ORDER:
        existing_new = session.scalar(
            select(JobStageEvent).where(
                JobStageEvent.job_id == job.id,
                JobStageEvent.stage == status.value,
            )
        )
        if existing_new is None:
            session.add(JobStageEvent(job_id=job.id, stage=status.value, started_at=now))
        else:
            existing_new.started_at = now
            existing_new.finished_at = None
    metrics.job_status_transitions.labels(status=status.value).inc()
    session.commit()


def _config_response(*, restart_required: list[str] | None = None) -> ConfigResponse:
    return ConfigResponse(
        config={
            key: ConfigEntry(
                value=getattr(settings, key),
                source=settings.runtime_source(key),
                mutable=spec.mutable,
            )
            for key, spec in RUNTIME_CONFIG.items()
        },
        restart_required=restart_required or [],
    )


@router.get("/api/auth/config", response_model=AuthConfigResponse)
def get_auth_config(request: Request, response: Response) -> AuthConfigResponse:
    _no_store(response)
    return AuthConfigResponse(
        clerk_publishable_key=settings.clerk_publishable_key.strip(),
        clerk_frontend_api=settings.clerk_frontend_api.strip(),
        trusted_network=is_trusted_lan_request(request),
    )


@router.get("/api/config", response_model=ConfigResponse)
def get_config(_actor: Actor = Depends(require_operator_auth)) -> ConfigResponse:
    return _config_response()


@router.post("/api/config", response_model=ConfigResponse)
def update_config(
    body: dict[str, object] = Body(...),
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
) -> ConfigResponse:
    unknown = sorted(set(body) - set(RUNTIME_CONFIG))
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown config keys: {', '.join(unknown)}")

    immutable = sorted(k for k in body if k in RUNTIME_CONFIG and not RUNTIME_CONFIG[k].mutable)
    if immutable:
        raise HTTPException(status_code=400, detail=f"read-only config keys: {', '.join(immutable)}")

    parsed: dict[str, bool | float | int | str] = {}
    errors: dict[str, str] = {}
    for key, value in body.items():
        try:
            parsed[key] = parse_runtime_config_value(key, value)
        except ValueError as exc:
            errors[key] = str(exc)
    if errors:
        raise HTTPException(status_code=400, detail=errors)

    existing_rows = dict(session.execute(select(AppConfig.key, AppConfig.value)).all())
    serialized_values = {
        key: serialize_runtime_config_value(value)
        for key, value in parsed.items()
    }
    try:
        settings.runtime_overlay(existing_rows | serialized_values)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    for key, serialized in serialized_values.items():
        row = session.get(AppConfig, key)
        if row is None:
            session.add(AppConfig(key=key, value=serialized))
        else:
            row.value = serialized
    session.commit()
    restart_required = [
        key for key in parsed if RUNTIME_CONFIG[key].restart_required
    ]
    return _config_response(restart_required=restart_required)


@router.post("/api/config/rotate-token", response_model=MachineBearerRotateView)
def rotate_token(
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
) -> MachineBearerRotateView:
    """Rotate the machine bearer token without a restart.

    The new plaintext token is returned exactly once; only its SHA-256 hash is
    persisted in app_config. The previously active token is demoted into the
    previous generation and stays accepted for machine_bearer_grace_seconds
    so in-flight callers finish their request before the old token stops
    working. After the grace window the old token is rejected on the next
    request (see scribe.api.tokens).
    """
    new_token = rotate_machine_bearer_token(session)
    return MachineBearerRotateView(
        token=new_token,
        grace_seconds=settings.machine_bearer_grace_seconds,
    )


def _user_view(user: User) -> UserAdminView:
    return UserAdminView(
        id=user.id,
        owner_id=user.owner_id,
        clerk_subject=user.clerk_subject,
        primary_email=user.primary_email,
        display_name=user.display_name,
        role=user.role,
        disabled=user.disabled,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


@router.get("/api/auth/me", response_model=CurrentUserView)
def auth_me(actor: Actor = Depends(require_actor)) -> CurrentUserView:
    return CurrentUserView(
        authenticated=True,
        kind=actor.kind,
        role=actor.role,
        user_id=actor.user_id,
        owner_id=actor.owner_id,
        email=actor.email,
        display_name=actor.display_name,
    )


def _actor_has_clerk_user_session(actor: Actor) -> bool:
    """Only a real Clerk user session may mint a portable, owner-scoped
    extension token (#462): a JWKS-verified Clerk JWT, or the test-mode header
    identity while ``auth_test_mode`` is on. Trusted-LAN, legacy
    unverified-JWT and machine actors have no user, and an extension token
    must not mint further tokens for itself."""
    if actor.user_id is None:
        return False
    if actor.kind == "clerk":
        return True
    return actor.kind == "clerk-test" and settings.auth_test_mode


@router.post("/api/auth/extension-token", response_model=ExtensionTokenView)
def create_extension_token(
    body: ExtensionTokenCreate,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> ExtensionTokenView:
    if not _actor_has_clerk_user_session(actor):
        raise HTTPException(status_code=403, detail="extension tokens require a signed-in Scribe user")
    token = new_extension_token()
    session.add(
        ExtensionToken(
            user_id=actor.user_id,
            token_hash=token_hash(token),
            label=body.label.strip() if body.label and body.label.strip() else "Chrome extension",
        )
    )
    session.commit()
    return ExtensionTokenView(token=token)


@router.get("/api/admin/users", response_model=list[UserAdminView])
def list_users(
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> list[UserAdminView]:
    rows = session.scalars(select(User).order_by(User.id)).all()
    return [_user_view(user) for user in rows]


@router.post("/api/admin/users", response_model=UserAdminView, status_code=201)
def add_user(
    body: UserAdminCreate,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> UserAdminView:
    email = body.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="valid email is required")
    if body.role not in {"admin", "user"}:
        raise HTTPException(status_code=422, detail="role must be admin or user")
    existing = session.scalar(select(User).where(User.primary_email == email))
    if existing is not None:
        existing.display_name = body.display_name
        existing.role = body.role
        existing.disabled = False
        session.commit()
        session.refresh(existing)
        return _user_view(existing)
    owner = Owner(display_name=body.display_name or email)
    user = User(owner=owner, primary_email=email, display_name=body.display_name, role=body.role)
    session.add(user)
    session.commit()
    session.refresh(user)
    return _user_view(user)


@router.post("/api/admin/users/{user_id}/disable", response_model=UserAdminView)
def disable_user(
    user_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_admin_actor),
) -> UserAdminView:
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail=f"user {user_id} not found")
    if actor.user_id == user.id:
        raise HTTPException(status_code=400, detail="cannot disable your own admin account")
    if user.role == "admin" and not user.disabled:
        active_admins = session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.role == "admin", User.disabled.is_(False))
        )
        if active_admins is not None and active_admins <= 1:
            raise HTTPException(status_code=400, detail="cannot disable the last active admin account")
    user.disabled = True
    session.commit()
    session.refresh(user)
    return _user_view(user)


@router.post("/api/admin/users/{user_id}/role", response_model=UserAdminView)
def update_user_role(
    user_id: int,
    body: UserAdminRoleUpdate,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> UserAdminView:
    if body.role not in {"admin", "user"}:
        raise HTTPException(status_code=422, detail="role must be admin or user")
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail=f"user {user_id} not found")
    if body.role == "user" and user.role == "admin" and not user.disabled:
        active_admins = session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.role == "admin", User.disabled.is_(False))
        )
        if active_admins is not None and active_admins <= 1:
            raise HTTPException(status_code=400, detail="cannot demote the last active admin account")
    user.role = body.role
    session.commit()
    session.refresh(user)
    return _user_view(user)


@router.post("/api/admin/users/{user_id}/enable", response_model=UserAdminView)
def enable_user(
    user_id: int,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> UserAdminView:
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail=f"user {user_id} not found")
    user.disabled = False
    session.commit()
    session.refresh(user)
    return _user_view(user)


@router.get("/preflight", response_model=PreflightResponse, tags=["meta"])
def preflight(
    url: str = Query("", description="URL to classify"),
    _actor: Actor = Depends(require_actor),
) -> PreflightResponse:
    """Would the deployed yt-dlp treat ``url`` as a single playable video?
    Offline, read-only — no job row, no DB write, no network (#339).

    The extension calls this before submitting: ``single_media`` URLs
    auto-submit on one click; everything else (containers, generic-only,
    unsupported) drops to a confirm step. Unsupported or malformed input is a
    normal 200 verdict, not an error — the caller is asking a question, not
    issuing a command. Same auth gate as ``POST /jobs``."""
    result = match_url(url)
    return PreflightResponse(
        supported=result.supported,
        extractor=result.extractor,
        return_type=result.return_type,
        single_media=result.single_media,
        generic_only=result.generic_only,
    )


@router.post("/jobs", response_model=JobView, status_code=201)
def create_job(
    body: JobCreate,
    request: Request,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> JobView:
    """Submit a video URL. Deduplicates by video_id against **done** transcripts,
    in-flight jobs, and **partial** transcripts (whisper succeeded but summary
    failed). Partial-dedup links the existing transcript and enqueues a
    summary-only retry — the worker resume path reuses the existing whisper
    output, so no new Vast spend and no duplicate Transcript row."""
    return _create_url_job(body, request, session, actor)


def _acceptance_run_id(request: Request) -> str:
    trace = request_correlation_id(request)
    if not re.fullmatch(r"scribe-verify-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", trace):
        raise HTTPException(status_code=422, detail="an acceptance run X-Request-ID is required")
    return trace


@router.post("/admin/acceptance/jobs", response_model=JobView, status_code=201)
def create_acceptance_job(
    body: JobCreate,
    request: Request,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_admin_actor),
) -> JobView:
    """Submit an isolated public YouTube fixture without resuming existing work."""
    _acceptance_run_id(request)
    if parse_youtube_video_id(body.url) is None:
        raise HTTPException(status_code=422, detail="acceptance jobs require a YouTube video URL")
    body = JobCreate(url=body.url, source=ACCEPTANCE_JOB_SOURCE, notify=False)
    return _create_url_job(body, request, session, actor, create_only=True)


def _create_url_job(
    body: JobCreate, request: Request, session: Session, actor: Actor, *, create_only: bool = False,
) -> JobView:
    if body.youtube_cookies is not None:
        # Per-job cookies are an owner-attached credential (#308 layer B);
        # machine-bearer and trusted-LAN actors are not tied to a human owner,
        # so they cannot supply cookies on someone else's behalf. We check
        # auth before validating shape so an anonymous caller can't probe
        # the format checker.
        #
        # LAN opt-in (#405): in a single-operator LAN deployment the LAN actor
        # *is* the owner and the cookies come from the operator's own browser
        # session. When SCRIBE_LAN_YOUTUBE_COOKIES_ENABLED is on, a plain
        # trusted-LAN actor may attach cookies; the job is attributed to the
        # default owner via current_owner() below. The is_trusted_lan check
        # excludes machine-bearer actors (shared infra credential) and the
        # request-level check re-affirms the caller is on the trusted network,
        # so public/non-LAN callers stay rejected.
        #
        # Two guards close review gaps in that exception:
        #  - default_owner() must resolve, else current_owner() below returns
        #    None and the blob would be stashed for a job with no owner
        #    attribution — the very identity this exception depends on.
        #  - lan_request_proxy_safe() rejects the undeclared-reverse-proxy case
        #    (proxy on a trusted address, trusted_proxies unset) where a
        #    forwarded external caller would otherwise be laundered into the
        #    trusted CIDR by the proxy's own peer address. X-Forwarded-For is
        #    never trusted in that mode; its presence only flags the proxy.
        #    is_trusted_lan_request() applies the same check; it is repeated
        #    here so this privilege never depends on that detail.
        lan_cookies_ok = (
            settings.lan_youtube_cookies_enabled
            and actor.is_trusted_lan
            and default_owner() is not None
            and lan_request_proxy_safe(request)
            and is_trusted_lan_request(request)
        )
        if actor.owner_id is None and not lan_cookies_ok:
            raise HTTPException(
                status_code=403,
                detail="youtube_cookies requires owner or extension-token authentication",
            )
        try:
            validate_youtube_cookies(body.youtube_cookies)
        except CookieValidationError as exc:
            # detail is value-free by construction (see schemas.py).
            raise HTTPException(status_code=422, detail=str(exc)) from None
        # Hand-off: the validated blob is stashed in the in-process
        # cookie_jar after the Job row is committed (#313). It never
        # touches the DB, the response, or the log buffer.
    video_id = initial_video_key(body.url)

    # Per-job toggles (#296). A blank/whitespace-only prompt is treated as
    # "use the active template" so the Capture sheet's empty textarea does not
    # override the prompt with nothing.
    summary_prompt = (body.summary_prompt or "").strip() or None

    owner = current_owner(request, session)
    correlation_id = request_correlation_id(request)
    transcripts = select(Transcript).where(Transcript.video_id == video_id)
    active_jobs = select(Job).where(Job.video_id == video_id, Job.status.in_(_ACTIVE))
    if not create_only:
        transcripts = transcripts.where(Transcript.acceptance_run_id.is_(None))
        active_jobs = active_jobs.where(Job.acceptance_run_id.is_(None))
    done = session.scalar(
        _actor_filter(
            transcripts.where(Transcript.summary_md.is_not(None)),
            Transcript,
            actor,
        ).order_by(Transcript.id.desc())
    )
    if done is not None:
        if create_only:
            raise HTTPException(status_code=409, detail="a completed transcript already exists for the fixture")
        # dedup-done bypasses the cost cap: no new GPU work happens
        return JobView(job_id=done.job_id, url=body.url, video_id=video_id,
                       **_source_fields(body.url),
                       status=JobStatus.done.value, deduplicated=True, transcript=_brief(done))

    active = session.scalar(
        _actor_filter(
            active_jobs,
            Job,
            actor,
        ).order_by(Job.id.desc())
    )
    if active is not None:
        if create_only:
            raise HTTPException(status_code=409, detail="an active job already exists for the fixture")
        # dedup-active also bypasses: the in-flight job is already spending its budget
        return JobView(job_id=active.id, url=active.url, video_id=video_id,
                       **_source_fields(active.url),
                       status=active.status.value, deduplicated=True,
                       correlation_id=active.correlation_id)

    # Partial dedup + resume: a prior run produced the transcript but summary
    # failed (e.g. summary-provider outage). Queue a fresh Job whose worker will
    # detect the partial via _find_partial_transcript, skip download+whisper,
    # and only re-run the summary step. This costs no Vast/GPU, never produces
    # a duplicate Transcript row, and lets us report the existing partial back
    # to the caller so they can navigate to it immediately.
    partial = session.scalar(
        _actor_filter(
            transcripts.where(Transcript.summary_md.is_(None)),
            Transcript,
            actor,
        ).order_by(Transcript.id.desc())
    )
    if partial is not None:
        if create_only:
            raise HTTPException(status_code=409, detail="a partial transcript already exists for the fixture")
        retry = Job(
            url=body.url, video_id=video_id, status=JobStatus.queued,
            source=body.source,
            callback_url=str(body.callback_url) if body.callback_url else None,
            correlation_id=correlation_id,
            summarize=body.summarize,
            notify=body.notify,
            summary_prompt=summary_prompt,
            owner_subject=owner.subject if owner else None,
            owner_email=owner.email if owner else None,
            owner_display_name=owner.display_name if owner else None,
            owner_id=actor.owner_id,
        )
        session.add(retry)
        session.flush()
        record_job_stage_start(session, retry, JobStatus.queued)
        if body.youtube_cookies is not None:
            cookie_jar.stash(retry.id, body.youtube_cookies)
        try:
            session.commit()
        except Exception:
            if body.youtube_cookies is not None:
                cookie_jar.discard(retry.id)
            raise
        metrics.job_status_transitions.labels(status=JobStatus.queued.value).inc()
        wakeup.notify_job_queued()
        return JobView(
            job_id=retry.id, url=body.url, video_id=video_id,
            **_source_fields(body.url),
            status=retry.status.value, deduplicated=True,
            transcript=_brief(partial),
            callback_url=retry.callback_url,
            correlation_id=correlation_id,
        )

    # Only fresh, non-resume submissions trigger the rolling spend cap.
    cap = settings.daily_spend_cap_usd
    if cap > 0:
        # Serialise the check+insert so two concurrent POSTs can't both pass.
        # Transaction-scoped advisory lock — cheap; auto-released at commit.
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _CAP_LOCK_KEY})
        spent = _recent_vast_spend_usd(session)
        if spent >= cap:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"daily Vast spend cap reached: ${spent:.4f} >= ${cap:.4f} (rolling 24h). "
                    "Resubmit after the window opens, or raise SCRIBE_DAILY_SPEND_CAP_USD."
                ),
            )

    job = Job(
        url=body.url, video_id=video_id, status=JobStatus.queued,
        source=body.source,
        callback_url=str(body.callback_url) if body.callback_url else None,
        correlation_id=correlation_id,
        acceptance_run_id=correlation_id if create_only else None,
        summarize=body.summarize,
        notify=body.notify,
        summary_prompt=summary_prompt,
        owner_subject=owner.subject if owner else None,
        owner_email=owner.email if owner else None,
        owner_display_name=owner.display_name if owner else None,
        owner_id=actor.owner_id,
    )
    session.add(job)
    session.flush()
    record_job_stage_start(session, job, JobStatus.queued)
    if body.youtube_cookies is not None:
        cookie_jar.stash(job.id, body.youtube_cookies)
    try:
        session.commit()
    except Exception:
        if body.youtube_cookies is not None:
            cookie_jar.discard(job.id)
        raise
    metrics.job_status_transitions.labels(status=JobStatus.queued.value).inc()
    wakeup.notify_job_queued()
    return JobView(
        job_id=job.id, url=job.url, video_id=video_id, status=job.status.value,
        **_source_fields(job.url),
        callback_url=job.callback_url,
        correlation_id=correlation_id,
    )


@router.post("/jobs/upload", response_model=JobView, status_code=201)
async def create_upload_job(
    request: Request,
    file: UploadFile = File(...),
    source: str | None = Form(None),
    summarize: bool = Form(True),
    notify: bool = Form(True),
    # Same ceiling as JobCreate.summary_prompt (JSON POST /jobs): a too-long
    # prompt is rejected with 422 at request parsing, so a multipart upload
    # can't smuggle an oversize prompt payload past the API contract (#408).
    summary_prompt: str | None = Form(None, max_length=SUMMARY_PROMPT_MAX_CHARS),
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> JobView:
    """Upload a local video/audio file for transcription + summary (#408).

    The body is streamed to disk in chunks (never buffered in memory),
    validated with ffprobe, deduplicated by content SHA-256, and enqueued like
    a normal job. After transcript + summary complete, the worker transcodes a
    downscaled archival copy, stores it in R2, and deletes the original upload
    and the working WAV. YouTube/URL jobs (POST /jobs) are unaffected.

    - 503 when media storage is unconfigured (feature off).
    - 413 when the body exceeds SCRIBE_UPLOAD_MAX_BYTES.
    - 422 when the file is empty or not decodable media.
    Same `require_actor` auth as POST /jobs.
    """
    if not media_store.is_configured():
        raise HTTPException(
            status_code=503,
            detail="media storage is not configured; file uploads are unavailable.",
        )

    owner = current_owner(request, session)
    correlation_id = request_correlation_id(request)
    prompt_override = (summary_prompt or "").strip() or None

    # Stream the body to a staging file, hashing as we go, enforcing the size
    # cap mid-stream so an oversize upload is rejected without buffering it.
    max_bytes = settings.upload_max_bytes
    staging_path = uploads.new_staging_path(file.filename)
    hasher = hashlib.sha256()
    size = 0
    try:
        with staging_path.open("wb") as fh:
            while True:
                chunk = await file.read(uploads.CHUNK_SIZE)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise uploads.UploadTooLargeError(max_bytes)
                hasher.update(chunk)
                fh.write(chunk)
    except uploads.UploadTooLargeError as exc:
        uploads.discard_staging(staging_path)
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except Exception:
        uploads.discard_staging(staging_path)
        raise
    finally:
        await file.close()

    if size == 0:
        uploads.discard_staging(staging_path)
        raise HTTPException(status_code=422, detail="uploaded file is empty")

    # ffprobe validation before the file enters the transcribe pipeline.
    try:
        probe = ffmpeg.probe_media(staging_path)
    except ffmpeg.FfmpegError as exc:
        uploads.discard_staging(staging_path)
        raise HTTPException(status_code=422, detail=f"invalid media file: {exc}") from None
    if not probe.has_audio:
        uploads.discard_staging(staging_path)
        raise HTTPException(status_code=422, detail=ffmpeg.NO_AUDIO_STREAM_MESSAGE)

    video_id = f"upload:{hasher.hexdigest()[:16]}"
    filename = uploads.safe_filename(file.filename)
    url = f"upload:{filename}"

    # Dedup against done + active jobs with identical content. A partial
    # (summary-failed) upload is intentionally NOT deduplicated: a re-upload
    # supplies a fresh archival source, so a clean re-run is the right result.
    done = session.scalar(
        _actor_filter(
            select(Transcript).where(Transcript.video_id == video_id, Transcript.summary_md.is_not(None)),
            Transcript,
            actor,
        ).order_by(Transcript.id.desc())
    )
    if done is not None:
        uploads.discard_staging(staging_path)
        return JobView(
            job_id=done.job_id, url=url, video_id=video_id, **_source_fields(url),
            status=JobStatus.done.value, deduplicated=True, transcript=_brief(done),
        )

    active = session.scalar(
        _actor_filter(
            select(Job).where(Job.video_id == video_id, Job.status.in_(_ACTIVE)),
            Job,
            actor,
        ).order_by(Job.id.desc())
    )
    if active is not None:
        uploads.discard_staging(staging_path)
        return JobView(
            job_id=active.id, url=active.url, video_id=video_id, **_source_fields(active.url),
            status=active.status.value, deduplicated=True, correlation_id=active.correlation_id,
        )

    # Upload jobs run through the same Vast transcribe chain as POST /jobs, so
    # they must respect the rolling daily spend cap too — otherwise a multipart
    # upload is a trivial way to bypass it. Serialise the check+insert with the
    # shared advisory lock so two concurrent submissions can't both slip under
    # the cap. Applied only after dedup (dedup-done/active reuse existing work
    # and spend nothing new), mirroring POST /jobs.
    cap = settings.daily_spend_cap_usd
    if cap > 0:
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _CAP_LOCK_KEY})
        spent = _recent_vast_spend_usd(session)
        if spent >= cap:
            uploads.discard_staging(staging_path)
            raise HTTPException(
                status_code=429,
                detail=(
                    f"daily Vast spend cap reached: ${spent:.4f} >= ${cap:.4f} (rolling 24h). "
                    "Resubmit after the window opens, or raise SCRIBE_DAILY_SPEND_CAP_USD."
                ),
            )

    job = Job(
        url=url, video_id=video_id, status=JobStatus.queued,
        source=source or "upload",
        title=filename,
        correlation_id=correlation_id,
        summarize=summarize,
        notify=notify,
        summary_prompt=prompt_override,
        owner_subject=owner.subject if owner else None,
        owner_email=owner.email if owner else None,
        owner_display_name=owner.display_name if owner else None,
        owner_id=actor.owner_id,
    )
    session.add(job)
    session.flush()
    record_job_stage_start(session, job, JobStatus.queued)
    try:
        uploads.promote_to_job(staging_path, job.id, file.filename)
        session.commit()
    except Exception:
        uploads.discard_staging(staging_path)
        uploads.cleanup(job.id)
        raise
    metrics.job_status_transitions.labels(status=JobStatus.queued.value).inc()
    wakeup.notify_job_queued()
    return JobView(
        job_id=job.id, url=job.url, video_id=video_id, status=job.status.value,
        **_source_fields(job.url), title=filename, correlation_id=correlation_id,
    )


@router.get("/jobs/quote", response_model=JobQuote)
def quote_job(
    url: str = Query(max_length=2048, description="Video the client is about to submit"),
    duration_seconds: float = Query(0, ge=0, le=7 * 24 * 3600, allow_inf_nan=False),
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> JobQuote:
    """Is this video here already, and what would its transcription cost?

    Read-only. A client that uploads the audio itself (POST /jobs/upload) is
    deduplicated by content only, so it asks here first by the address."""
    video_id = initial_video_key(url)
    transcript = session.scalar(
        _actor_filter(
            select(Transcript).where(
                Transcript.video_id == video_id,
                Transcript.acceptance_run_id.is_(None),
            ),
            Transcript,
            actor,
        ).order_by(Transcript.id.desc()).limit(1)
    )
    known_id, known_status = (transcript.job_id, JobStatus.done.value) if transcript else (None, None)
    if known_id is None:
        active = session.scalar(
            _actor_filter(
                select(Job).where(
                    Job.video_id == video_id,
                    Job.status.in_(_ACTIVE),
                    Job.acceptance_run_id.is_(None),
                ),
                Job,
                actor,
            ).order_by(Job.id.desc()).limit(1)
        )
        if active is not None:
            known_id, known_status = active.id, active.status.value
    provider, estimated = transcribe_providers.estimate_cost_usd(duration_seconds)
    return JobQuote(
        video_id=video_id,
        known_job_id=known_id,
        known_status=known_status,
        provider=provider,
        estimated_usd=None if estimated is None else round(estimated, 4),
    )


@router.get("/jobs/{job_id}", response_model=JobView)
def get_job(
    job_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> JobView:
    job = _require_owned_job(session, job_id, actor)
    return render_job_view(session, job)


def _sse_data(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


async def _stream_job_logs(job_id: int, session: Session | None = None):
    version, lines = job_log_buffer.snapshot(job_id)
    for line in lines:
        yield _sse_data(line)

    discard_on_exit = False
    try:
        while True:
            await asyncio.sleep(0.5)
            version, lines = job_log_buffer.since(job_id, version)
            for line in lines:
                yield _sse_data(line)
            if not lines:
                yield ":\n\n"
            if session is not None:
                session.expire_all()
                job = session.get(Job, job_id)
                if job is None or job.status in _TERMINAL:
                    discard_on_exit = True
                    break
    finally:
        if discard_on_exit:
            job_log_buffer.discard(job_id)


@router.get("/api/jobs/{job_id}/log/stream", include_in_schema=False)
def stream_job_log(
    job_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> StreamingResponse:
    _require_owned_job(session, job_id, actor)
    return StreamingResponse(
        _stream_job_logs(job_id, session),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/transcripts", response_model=list[TranscriptBrief])
def list_transcripts(
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    include_partial: bool = Query(False, description="Also return partial transcripts (summary pending)."),
) -> list[TranscriptBrief]:
    stmt = select(Transcript).order_by(Transcript.id.desc())
    stmt = _actor_filter(stmt, Transcript, actor)
    if not include_partial:
        stmt = stmt.where(Transcript.summary_md.is_not(None))
    rows = session.scalars(stmt.limit(limit).offset(offset)).all()
    return [_brief(t) for t in rows]


@router.get("/transcripts/{transcript_id}", response_model=TranscriptFull)
def get_transcript_detail(
    transcript_id: int,
    request: Request,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
):
    if _accepts_html(request):
        return RedirectResponse(url=f"/#/transcript/{transcript_id}", status_code=307)
    return _full(_require_owned_transcript(transcript_id, session, actor))


@router.delete("/admin/transcripts/{transcript_id}", status_code=204)
def admin_delete_transcript(
    transcript_id: int,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
) -> Response:
    """Remove a transcript and its owning job from the operator UI.

    Transcripts are created one-to-one from jobs, so deleting only the transcript
    would leave a confusing done job without its product. Deleting the owning job
    lets SQLAlchemy cascade transcript + stage-event cleanup together.
    """
    transcript = session.scalar(select(Transcript).where(Transcript.id == transcript_id).with_for_update())
    if transcript is None:
        raise HTTPException(status_code=404, detail=f"transcript {transcript_id} not found")
    job = session.get(Job, transcript.job_id)
    if job is not None and job.status in _ACTIVE:
        raise HTTPException(
            status_code=409,
            detail=f"job {job.id} is {job.status.value}; cannot delete an active transcript.",
        )

    session.delete(job if job is not None else transcript)
    session.commit()
    return Response(status_code=204)


@router.get("/api/library", response_model=LibraryResponse)
def api_library(
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
    q: str | None = Query(None, description="Fuzzy match against title and summary markdown."),
    tag: str | None = Query(None, description="Exact tag match."),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> LibraryResponse:
    """List transcript rows for the SPA Library view without full summary bodies."""
    _no_store(response)
    stmt = select(Transcript)
    stmt = _actor_filter(stmt, Transcript, actor)
    if q and q.strip():
        like = f"%{escape_like(q.strip())}%"
        stmt = stmt.where(or_(
            Transcript.title.ilike(like),
            Transcript.original_title.ilike(like),
            Transcript.summary_md.ilike(like),
        ))
    if tag and tag.strip():
        stmt = stmt.where(tag.strip() == any_(Transcript.tags))

    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = session.scalars(stmt.order_by(Transcript.id.desc()).limit(limit).offset(offset)).all()
    return LibraryResponse(
        rows=[_library_row(t) for t in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


def _stage_duration_s(event: JobStageEvent) -> int | None:
    if event.finished_at is None:
        return None
    return max(0, int((event.finished_at - event.started_at).total_seconds()))


def _job_stage_events(session: Session, job_ids: list[int]) -> dict[int, dict[str, JobStageEvent]]:
    events_by_job: dict[int, dict[str, JobStageEvent]] = {job_id: {} for job_id in job_ids}
    if not job_ids:
        return events_by_job
    for event in session.scalars(
        select(JobStageEvent)
        .where(JobStageEvent.job_id.in_(job_ids))
        .order_by(JobStageEvent.started_at)
    ):
        events_by_job[event.job_id][event.stage] = event
    return events_by_job


def _stage_views(job: Job, events: dict[str, JobStageEvent]) -> dict[str, JobStageView]:
    status = job.status.value
    status_rank = _STATUS_ORDER.get(status, -1)
    # `archiving` (#408) is a post-summary tail not shown on the SPA pipeline
    # timeline; rank it past every pipeline stage so all of them read `done`
    # while the archival copy uploads. URL/YouTube jobs never reach this state.
    if job.status == JobStatus.archiving:
        status_rank = len(_PIPELINE_STAGES)
    failed_stage = None
    if job.status == JobStatus.failed:
        ordered_events = [event for event in events.values() if event.stage in _STATUS_ORDER]
        if ordered_events:
            latest = max(ordered_events, key=lambda event: event.started_at)
            failed_stage = latest.stage
            status_rank = _STATUS_ORDER[latest.stage]
        else:
            failed_stage = JobStatus.queued.value
            status_rank = _STATUS_ORDER[failed_stage]
    views: dict[str, JobStageView] = {}
    for stage in _PIPELINE_STAGES:
        event = events.get(stage)
        state = "pending"
        if failed_stage == stage:
            state = "failed"
        elif status == stage:
            state = "active" if stage != JobStatus.done.value else "done"
        elif status_rank > _STATUS_ORDER[stage]:
            state = "done"
        started_at = event.started_at if event else None
        finished_at = event.finished_at if event else None
        if stage == JobStatus.queued.value and started_at is None:
            started_at = job.created_at
        if state == "done" and finished_at is None and stage != JobStatus.done.value:
            finished_at = job.updated_at
        views[stage] = JobStageView(
            state=state,
            started_at=started_at,
            finished_at=finished_at,
            duration_s=_stage_duration_s(event) if event else None,
            progress=0.0 if state == "active" else None,
        )
    return views


@router.get("/api/jobs/active", response_model=ActiveJobsResponse, response_model_exclude_none=True)
def api_jobs_active(
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> ActiveJobsResponse:
    """Return all queued/in-flight jobs with derived pipeline stage state."""
    _no_store(response)
    stmt = _actor_filter(select(Job).where(Job.status.in_(_ACTIVE)), Job, actor)
    jobs = session.scalars(stmt.order_by(Job.id)).all()
    if not jobs:
        return ActiveJobsResponse(jobs=[])

    job_ids = [job.id for job in jobs]
    events_by_job = _job_stage_events(session, job_ids)

    video_ids = {job.video_id for job in jobs}
    transcripts = session.scalars(
        _actor_filter(
            select(Transcript).where(Transcript.video_id.in_(video_ids)),
            Transcript,
            actor,
        ).order_by(Transcript.id.desc())
    ).all()
    title_by_video: dict[str, str] = {}
    for transcript in transcripts:
        title_by_video.setdefault(transcript.video_id, transcript.title)

    now = dt.datetime.now(dt.UTC)
    return ActiveJobsResponse(
        jobs=[
            ActiveJobView(
                id=job.id,
                video_id=job.video_id,
                url=job.url,
                **_source_fields(job.url),
                title=job.title or title_by_video.get(job.video_id),
                status=job.status.value,
                source=job.source,
                started_at=events_by_job[job.id].get(JobStatus.queued.value, None).started_at
                if JobStatus.queued.value in events_by_job[job.id]
                else job.created_at,
                elapsed_s=max(0, int((now - job.created_at).total_seconds())),
                stages=_stage_views(job, events_by_job[job.id]),
            )
            for job in jobs
        ]
    )


@router.get("/api/jobs/recent-failures", response_model=RecentFailuresResponse, response_model_exclude_none=True)
def api_jobs_recent_failures(
    response: Response,
    request: Request,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
    limit: int = Query(10, ge=1, le=50),
) -> RecentFailuresResponse:
    """Return the newest failed jobs for the Queue failure rail."""
    _no_store(response)
    owner = current_owner(request, session)
    jobs = session.scalars(
        _owner_filter(select(Job).where(Job.status == JobStatus.failed), Job, owner)
        .order_by(Job.updated_at.desc(), Job.id.desc())
        .limit(limit)
    ).all()
    if not jobs:
        return RecentFailuresResponse(jobs=[])

    # The breaker state is process-wide, but only rows whose retry will need
    # transcription (no reusable partial transcript) are delayed by it.
    chain_wait_s = transcribe_providers.chain_wait_for_settings(settings)
    if chain_wait_s is not None:
        # Same cap as admin_retry_job: a retry is never delayed past its deadline.
        chain_wait_s = min(chain_wait_s, settings.transcribe_recovery_max_wait_secs)
    retry_not_before = (
        dt.datetime.now(dt.UTC) + dt.timedelta(seconds=chain_wait_s)
        if chain_wait_s is not None
        else None
    )
    delayed_retry_ids = (
        {job.id for job in jobs if recovery_needs_transcription(session, job)}
        if chain_wait_s is not None
        else set()
    )
    events_by_job = _job_stage_events(session, [job.id for job in jobs])
    video_ids = {job.video_id for job in jobs}
    transcripts = session.scalars(
        _owner_filter(
            select(Transcript).where(Transcript.video_id.in_(video_ids)),
            Transcript,
            owner,
        ).order_by(Transcript.id.desc())
    ).all()
    title_by_video: dict[str, str] = {}
    for transcript in transcripts:
        title_by_video.setdefault(transcript.video_id, transcript.title)

    return RecentFailuresResponse(
        jobs=[
            FailedJobView(
                id=job.id,
                video_id=job.video_id,
                url=job.url,
                title=job.title or title_by_video.get(job.video_id),
                source=job.source,
                error=job.error,
                failed_at=job.updated_at,
                stages=_stage_views(job, events_by_job[job.id]),
                retry_not_before=retry_not_before if job.id in delayed_retry_ids else None,
                retry_after_seconds=(
                    math.ceil(chain_wait_s) if job.id in delayed_retry_ids else None
                ),
            )
            for job in jobs
        ]
    )


_JOB_HISTORY_STATUSES = frozenset(status.value for status in JobStatus)


@router.get("/api/jobs", response_model=JobHistoryResponse, response_model_exclude_none=True)
def api_jobs_history(
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = Query(None, description="Optional JobStatus value to filter the history."),
) -> JobHistoryResponse:
    """Return every job for the actor, newest first, with pagination + total count."""
    _no_store(response)
    base = _actor_filter(select(Job), Job, actor)
    if status is not None:
        if status not in _JOB_HISTORY_STATUSES:
            allowed = ", ".join(sorted(_JOB_HISTORY_STATUSES))
            raise HTTPException(status_code=422, detail=f"status must be one of: {allowed}")
        base = base.where(Job.status == JobStatus(status))

    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    jobs = session.scalars(base.order_by(Job.id.desc()).limit(limit).offset(offset)).all()
    if not jobs:
        return JobHistoryResponse(jobs=[], total=int(total), limit=limit, offset=offset)

    video_ids = {job.video_id for job in jobs}
    transcripts = session.scalars(
        _actor_filter(
            select(Transcript).where(Transcript.video_id.in_(video_ids)),
            Transcript,
            actor,
        ).order_by(Transcript.id.desc())
    ).all()
    title_by_video: dict[str, str] = {}
    transcript_id_by_job: dict[int, int] = {}
    for transcript in transcripts:
        title_by_video.setdefault(transcript.video_id, transcript.title)
        transcript_id_by_job[transcript.job_id] = transcript.id

    return JobHistoryResponse(
        jobs=[
            JobHistoryRow(
                id=job.id,
                video_id=job.video_id,
                url=job.url,
                **_source_fields(job.url),
                title=job.title or title_by_video.get(job.video_id),
                status=job.status.value,
                source=job.source,
                error=job.error,
                created_at=job.created_at,
                updated_at=job.updated_at,
                transcript_id=transcript_id_by_job.get(job.id),
            )
            for job in jobs
        ],
        total=int(total),
        limit=limit,
        offset=offset,
    )


def _require_transcript(transcript_id: int, session: Session) -> Transcript:
    t = session.get(Transcript, transcript_id)
    if t is None:
        raise HTTPException(status_code=404, detail=f"transcript {transcript_id} not found")
    return t


def _require_owned_transcript(transcript_id: int, session: Session, actor: Actor) -> Transcript:
    t = _require_transcript(transcript_id, session)
    if actor.is_admin:
        return t
    if actor.owner_id is not None and t.owner_id == actor.owner_id:
        return t
    if actor.subject is not None and t.owner_subject == actor.subject:
        return t
    raise HTTPException(status_code=404, detail=f"transcript {transcript_id} not found")


def _parse_share_target_kind(value: str) -> ShareTargetKind:
    try:
        return ShareTargetKind(value)
    except ValueError as exc:
        allowed = ", ".join(kind.value for kind in ShareTargetKind)
        raise HTTPException(status_code=422, detail=f"target_kind must be one of: {allowed}") from exc


@router.get("/api/transcripts/{transcript_id}/share-links", response_model=list[ShareLinkView])
def list_share_links(
    transcript_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> list[ShareLinkView]:
    _require_owned_transcript(transcript_id, session, actor)
    stmt = (
        select(TranscriptShareLink)
        .where(TranscriptShareLink.transcript_id == transcript_id)
        .order_by(TranscriptShareLink.created_at.desc(), TranscriptShareLink.id.desc())
    )
    return [_share_link_view(link) for link in session.scalars(stmt).all()]


@router.post("/api/transcripts/{transcript_id}/share-links", response_model=ShareLinkCreated, status_code=201)
def create_share_link(
    transcript_id: int,
    body: ShareLinkCreate,
    request: Request,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> ShareLinkCreated:
    transcript = _require_owned_transcript(transcript_id, session, actor)
    target_kind = _parse_share_target_kind(body.target_kind)
    if target_kind == ShareTargetKind.summary_markdown and transcript.summary_md is None:
        raise HTTPException(status_code=409, detail=f"transcript {transcript_id} is partial (no summary yet)")
    token = secrets.token_urlsafe(32)
    link = TranscriptShareLink(
        token_hash=_share_token_hash(token),
        token_hint=token[-8:],
        transcript_id=transcript_id,
        target_kind=target_kind,
        created_by=_share_created_by(actor),
        expires_at=body.expires_at,
        label=body.label,
        recipient_note=body.recipient_note,
    )
    session.add(link)
    session.commit()
    session.refresh(link)
    return _share_link_view(link, token=token, request=request)


@router.post("/api/share-links/{share_link_id}/revoke", response_model=ShareLinkView)
def revoke_share_link(
    share_link_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> ShareLinkView:
    link = session.get(TranscriptShareLink, share_link_id)
    if link is None:
        raise HTTPException(status_code=404, detail="share link not found")
    _require_owned_transcript(link.transcript_id, session, actor)
    if link.revoked_at is None:
        link.revoked_at = dt.datetime.now(dt.UTC)
        session.commit()
        session.refresh(link)
    return _share_link_view(link)


def _valid_share_link(token: str, session: Session) -> TranscriptShareLink:
    link = session.scalar(
        select(TranscriptShareLink).where(TranscriptShareLink.token_hash == _share_token_hash(token))
    )
    if link is None:
        raise HTTPException(status_code=404, detail="share link not found")
    if link.revoked_at is not None:
        raise HTTPException(status_code=410, detail="share link revoked")
    now = dt.datetime.now(dt.UTC)
    if link.expires_at is not None and link.expires_at <= now:
        raise HTTPException(status_code=410, detail="share link expired")
    return link


def _split_share_suffix(token: str) -> tuple[str, str]:
    """Split an optional `.md`/`.txt` suffix off a share token.

    `secrets.token_urlsafe` never emits `.`, so the suffix is unambiguous.
    """
    for suffix in (".md", ".txt"):
        if token.endswith(suffix):
            return token[: -len(suffix)], suffix
    return token, ""


def _ai_transcript_response(
    link: TranscriptShareLink,
    *,
    raw_token: str,
    suffix: str,
    part: int | None,
    request: Request,
) -> Response:
    transcript = link.transcript
    body = ai_share.ai_document_body(transcript)
    chunks = ai_share.chunk_ai_body(body)
    parts = len(chunks)
    part_url = f"{_share_base(request)}/share/{raw_token}{suffix}?part="
    if part is None:
        served = body
        fields = ai_share.ai_header_fields(
            transcript,
            transcript.job,
            length=len(served),
            parts=parts,
            part_urls=[f"{part_url}{i}" for i in range(1, parts + 1)] if parts > 1 else (),
        )
    else:
        if part < 1 or part > parts:
            raise HTTPException(status_code=404, detail="share part not found")
        served = chunks[part - 1]
        fields = ai_share.ai_header_fields(
            transcript,
            transcript.job,
            length=len(served),
            part=part,
            parts=parts,
            next_url=f"{part_url}{part + 1}" if part < parts else None,
        )
    return Response(
        content=ai_share.render_ai_document(fields, served),
        media_type=_SHARE_SUFFIX_MEDIA_TYPES[suffix],
    )


def _bodyless(response: Response) -> Response:
    """HEAD twin of ``response``: same status and headers, empty body.

    Starlette would otherwise ship the body on HEAD (uvicorn drops it, the
    TestClient does not); the explicit content-length keeps the GET size.
    """
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    headers["content-length"] = str(len(response.body))
    return Response(content=b"", status_code=response.status_code, headers=headers)


def _serve_share(token: str, part: int | None, request: Request, session: Session, *, head: bool) -> Response:
    raw_token, suffix = _split_share_suffix(token)
    link = _valid_share_link(raw_token, session)
    if suffix and link.target_kind != ShareTargetKind.ai_transcript:
        raise HTTPException(status_code=404, detail="share link not found")

    transcript = link.transcript
    response: Response
    if link.target_kind == ShareTargetKind.ai_transcript:
        response = _ai_transcript_response(link, raw_token=raw_token, suffix=suffix, part=part, request=request)
    elif link.target_kind == ShareTargetKind.transcript_markdown:
        response = Response(content=transcript.transcript_md, media_type="text/markdown; charset=utf-8")
    elif link.target_kind == ShareTargetKind.summary_markdown:
        if transcript.summary_md is None:
            raise HTTPException(status_code=409, detail=f"transcript {transcript.id} is partial (no summary yet)")
        response = Response(content=transcript.summary_md, media_type="text/markdown; charset=utf-8")
    elif link.target_kind == ShareTargetKind.page:
        summary = _sanitize_share_html(
            md.markdown(transcript.summary_md or "", extensions=["extra", "sane_lists", "nl2br"])
        )
        page = (
            "<!doctype html><html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(transcript.title)} - scribe share</title>"
            "</head><body>"
            f"<main><h1>{html.escape(transcript.title)}</h1>"
            f"<p><a href=\"https://youtu.be/{html.escape(transcript.video_id)}\">YouTube</a></p>"
            f"<section>{summary}</section>"
            "</main></body></html>"
        )
        response = HTMLResponse(
            content=page,
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                )
            },
        )
    else:
        raise HTTPException(status_code=500, detail=f"unhandled share target kind: {link.target_kind}")

    if head:
        return _bodyless(response)

    # Count only successful fetches; 404 parts and 409 partial summaries have
    # already raised above. Atomic increment so concurrent fetches never race.
    session.execute(
        update(TranscriptShareLink)
        .where(TranscriptShareLink.id == link.id)
        .values(
            access_count=TranscriptShareLink.access_count + 1,
            last_accessed_at=func.now(),
        )
    )
    session.commit()
    return response


@router.get("/share/{token}", name="resolve_share_token")
def resolve_share_token(
    token: str,
    request: Request,
    part: int | None = Query(None, description="1-based chunk index (ai_transcript only)"),
    session: Session = Depends(get_session),
) -> Response:
    return _serve_share(token, part, request, session, head=False)


@router.head("/share/{token}", include_in_schema=False)
def head_share_token(
    token: str,
    request: Request,
    part: int | None = Query(None),
    session: Session = Depends(get_session),
) -> Response:
    try:
        return _serve_share(token, part, request, session, head=True)
    except HTTPException as exc:
        # Mirror the GET error (status, JSON content type and length) without
        # the body.
        return _bodyless(JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers))


def _prompt_error(exc: prompts.PromptError) -> HTTPException:
    if isinstance(exc, prompts.PromptNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


@router.get("/api/prompts", response_model=PromptListView, tags=["prompts"])
def list_prompt_versions(_actor: Actor = Depends(require_operator_auth)) -> PromptListView:
    try:
        active, versions = prompts.list_prompts()
    except prompts.PromptError as exc:
        raise _prompt_error(exc) from exc
    return PromptListView(
        active_version=active,
        versions=[
            PromptVersionView(
                id=version.id,
                len_chars=version.len_chars,
                len_tokens_est=version.len_tokens_est,
                first_line=version.first_line,
                is_active=version.is_active,
            )
            for version in versions
        ],
    )


@router.post("/api/prompts/active", response_model=PromptListView, tags=["prompts"])
def set_active_prompt(
    body: PromptActiveWrite,
    _actor: Actor = Depends(require_operator_auth),
) -> PromptListView:
    try:
        prompts.set_active_version(body.version)
        active, versions = prompts.list_prompts()
    except prompts.PromptError as exc:
        raise _prompt_error(exc) from exc
    return PromptListView(
        active_version=active,
        versions=[
            PromptVersionView(
                id=version.id,
                len_chars=version.len_chars,
                len_tokens_est=version.len_tokens_est,
                first_line=version.first_line,
                is_active=version.is_active,
            )
            for version in versions
        ],
    )


@router.post("/api/prompts/dry-run", response_model=PromptDryRunView, tags=["prompts"])
async def dry_run_prompt(
    body: PromptDryRunCreate,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
) -> PromptDryRunView:
    try:
        prompts.validate_version(body.version)
        # Validate the template exists before waiting on the codex lock.
        prompts.read_prompt(body.version)
    except prompts.PromptError as exc:
        raise _prompt_error(exc) from exc

    t = _require_transcript(body.transcript_id, session)
    log.info(
        "prompt_dry_run",
        extra={"prompt_version": body.version, "transcript_id": t.id, "video_id": t.video_id},
    )
    try:
        result = await asyncio.to_thread(
            summarizer.summarize,
            t.transcript_md,
            title=t.title,
            prompt_version=body.version,
            prompt_body=body.prompt_body,
        )
    except summarizer.SummarizeError as exc:
        raise HTTPException(status_code=502, detail=f"summarizer failed: {exc}") from exc
    return PromptDryRunView(
        version=body.version,
        transcript_id=t.id,
        summary_md=result.summary_md,
        tags=result.tags,
    )


@router.get("/api/prompts/{version}", tags=["prompts"])
def get_prompt_version(
    version: str,
    _actor: Actor = Depends(require_operator_auth),
) -> Response:
    try:
        body = prompts.read_prompt(version)
    except prompts.PromptError as exc:
        raise _prompt_error(exc) from exc
    return Response(content=body, media_type="text/markdown; charset=utf-8")


@router.post("/api/prompts/{version}", status_code=204, tags=["prompts"])
def write_prompt_version(
    version: str,
    body: PromptWrite,
    _actor: Actor = Depends(require_operator_auth),
) -> Response:
    try:
        prompts.write_prompt(version, body.body)
    except prompts.PromptError as exc:
        raise _prompt_error(exc) from exc
    return Response(status_code=204)


@router.get("/transcripts/{transcript_id}/transcript.md")
def get_transcript_md(
    transcript_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> Response:
    t = _require_owned_transcript(transcript_id, session, actor)
    return Response(content=t.transcript_md, media_type="text/markdown; charset=utf-8")


@router.get("/transcripts/{transcript_id}/segments.json", response_model=TranscriptSegments)
def get_transcript_segments(
    transcript_id: int,
    include: str | None = Query(
        default=None,
        description='Optional "words" to include per-segment word timings when stored.',
    ),
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> TranscriptSegments:
    """Timed segments (seconds) with speaker labels when the provider returned
    them. 404 when the transcript has no stored timings (legacy rows)."""
    t = _require_owned_transcript(transcript_id, session, actor)
    if not t.transcript_segments:
        raise HTTPException(status_code=404, detail=f"transcript {transcript_id} has no timestamps")
    include_words = include == "words"
    rows = segments_for_api(t.transcript_segments, include_words=include_words)
    return TranscriptSegments(
        transcript_id=t.id,
        transcribe_provider=t.transcribe_provider,
        speaker_count=speaker_count(t.transcript_segments),
        segments=[TranscriptSegment(**seg) for seg in rows],
    )


@router.get("/transcripts/{transcript_id}/summary.md")
def get_summary_md(
    transcript_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> Response:
    t = _require_owned_transcript(transcript_id, session, actor)
    if t.summary_md is None:
        raise HTTPException(
            status_code=409,
            detail=f"transcript {transcript_id} is partial (no summary yet); "
                   "POST /transcripts/{id}/resummarize to retry.",
        )
    return Response(content=t.summary_md, media_type="text/markdown; charset=utf-8")


@router.get("/transcripts/{transcript_id}/media")
def get_transcript_media(
    transcript_id: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> Response:
    """Redirect to a short-lived presigned URL for the archival media (#408).

    Same owner-scoped auth as the rest of the transcript endpoints. 404 when the
    transcript has no archived media (URL/YouTube jobs, or an archive that has
    not completed); 503 when media storage is not configured.
    """
    t = _require_owned_transcript(transcript_id, session, actor)
    if not t.media_object_key:
        raise HTTPException(status_code=404, detail=f"transcript {transcript_id} has no archived media")
    if not media_store.is_configured():
        raise HTTPException(status_code=503, detail="media storage is not configured")
    try:
        url = media_store.generate_presigned_url(t.media_object_key)
    except media_store.MediaStoreError as exc:
        raise HTTPException(status_code=502, detail=f"could not sign media URL: {exc}") from exc
    return RedirectResponse(url=url, status_code=302)


# Transaction-scoped per-transcript locks reject overlapping API retries across
# processes without creating a new job or holding a row lock during inference.
_RESUMMARIZE_LOCK_NAMESPACE = 484

# One-shot flash cookie consumed by the web detail view. Value layout:
#   "<level>|<percent-encoded message>"
# Percent-encoding avoids Starlette's SimpleCookie quoting whenever the message
# contains a space or other token-illegal char (RFC 6265 §4.1.1), which would
# otherwise leak raw quotes back to the client and the template.
FLASH_COOKIE = "scribe_flash"
CSRF_COOKIE = "scribe_csrf"
_FLASH_MAX_AGE = 30
_FLASH_LEVELS = frozenset({"success", "error", "info"})


def _accepts_html(request: Request) -> bool:
    """Browser form submissions send text/html in Accept; JSON API clients send
    application/json. Used to route POST /resummarize between the web flow
    (303 + flash cookie) and the JSON flow (TranscriptBrief)."""
    return "text/html" in request.headers.get("accept", "").lower()


def _flash_redirect(transcript_id: int, message: str, *, level: str = "success") -> RedirectResponse:
    if level not in _FLASH_LEVELS:
        level = "info"
    response = RedirectResponse(url=f"/transcripts/{transcript_id}", status_code=303)
    response.set_cookie(
        FLASH_COOKIE,
        f"{level}|{quote(message, safe='')}",
        max_age=_FLASH_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return response


def _validate_csrf(request: Request, csrf_token: str | None) -> None:
    cookie_token = request.cookies.get(CSRF_COOKIE)
    if not cookie_token or not csrf_token or not secrets.compare_digest(cookie_token, csrf_token):
        raise HTTPException(status_code=403, detail="invalid CSRF token")


@router.post(
    "/transcripts/{transcript_id}/resummarize",
    response_model=TranscriptBrief,
    responses={303: {"description": "Web flow: redirect to transcript detail with flash cookie."}},
)
async def resummarize(
    transcript_id: int,
    request: Request,
    csrf_token: str | None = Form(None),
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
):
    """Re-run the summarizer on an existing transcript (partial or done) and
    UPDATE the row. Useful when codex was down at the time of the original job.

    Content-negotiates: HTML clients (the web UI button) get a 303 redirect to
    the detail page with a one-shot flash cookie; JSON clients get the usual
    TranscriptBrief payload.

    The blocking provider call runs in `asyncio.to_thread`. A PostgreSQL
    transaction advisory lock rejects overlapping retries of this transcript;
    active jobs are left to their worker, and a completed partial is preserved.
    No new Job, transcription, or automatic inference retry is created."""
    if _accepts_html(request) or csrf_token is not None:
        _validate_csrf(request, csrf_token)
    t = _require_transcript(transcript_id, session)
    locked = session.scalar(text("SELECT pg_try_advisory_xact_lock(:namespace, :transcript_id)"), {
        "namespace": _RESUMMARIZE_LOCK_NAMESPACE, "transcript_id": transcript_id,
    })
    if not locked:
        raise HTTPException(status_code=409, detail="Summary generation is already in progress for this transcript.")
    active = session.scalar(select(Job).where(
        Job.video_id == t.video_id, Job.owner_subject == t.owner_subject,
        Job.owner_id == t.owner_id, Job.status.in_(_ACTIVE),
    ).limit(1))
    if active is not None:
        raise HTTPException(status_code=409, detail="An active job is already processing this transcript.")
    original_summary = t.summary_md
    title = t.title
    transcript_md = t.transcript_md
    html_client = _accepts_html(request)
    try:
        result = await asyncio.to_thread(
            summarizer.summarize,
            transcript_md,
            title=title,
        )
    except summarizer.SummarizeError:
        # Exception text can come from a custom provider; the API owns this
        # safe message rather than reflecting it back into a flash or webhook.
        session.rollback()
        message = "Summary generation failed. The transcript is saved; retry its summary later."
        if html_client:
            return _flash_redirect(transcript_id, message, level="error")
        raise HTTPException(status_code=502, detail=message) from None

    # A worker may have completed this originally-partial transcript during the
    # provider call. Take the row lock only for write-back and adopt that result.
    session.refresh(t, with_for_update=True)
    if original_summary is None and t.summary_md is not None:
        session.commit()
        if html_client:
            return _flash_redirect(t.id, "Summary is already ready.", level="success")
        return _brief(t)
    if original_summary is not None and t.summary_md != original_summary:
        raise HTTPException(status_code=409, detail="The summary changed during regeneration; its current result is preserved.")
    was_partial = t.summary_md is None

    t.summary_md = inject_author_frontmatter(
        result.summary_md,
        author_name=t.author_name,
        author_handle=t.author_handle,
        author_url=t.author_url,
        source_platform=t.source_platform,
    )
    t.short_description = result.short_description
    t.tags = result.tags or None
    normalize_transcript_title(t, t.job)

    if was_partial:
        # Promote the owning job from failed to done so dedup (POST /jobs) and
        # GET /jobs/<id> stay consistent — without this, dedup returns done
        # while the job_id still reports failed with the old error.
        owning_job = session.get(Job, t.job_id)
        if owning_job is not None and owning_job.status == JobStatus.failed:
            owning_job.error = None
            transition_job_status(session, owning_job, JobStatus.done)
        metrics.transcripts_total.labels(kind="promoted").inc()

    session.commit()
    if html_client:
        return _flash_redirect(t.id, "Summary regenerated.", level="success")
    return _brief(t)


@router.post("/admin/alerts/test")
def admin_test_alert(_actor: Actor = Depends(require_admin_actor)) -> dict:
    """Send one test message to the operator alert channel (#477).

    Synchronous so the caller sees whether Telegram accepted it. `sent` is
    false when the channel is not configured or delivery failed (details in
    the service log)."""
    from scribe import __version__
    from scribe.alerts import alerts_configured, send_admin_alert

    configured = alerts_configured()
    sent = send_admin_alert(f"Scribe test alert (v{__version__}): operator channel works.")
    return {"alerts_configured": configured, "sent": sent}


@router.post("/admin/jobs/{job_id}/cancel", response_model=JobView)
def admin_cancel_job(
    job_id: int,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
) -> JobView:
    """Mark an in-flight job failed so workers and queue polling stop tracking it."""
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    if job.status in _TERMINAL:
        raise HTTPException(
            status_code=409,
            detail=f"job {job_id} is {job.status.value} (terminal); cancel is only allowed for active jobs.",
        )

    job.error = "cancelled by operator"
    transition_job_status(session, job, JobStatus.failed)
    metrics.job_status_transitions.labels(status=JobStatus.failed.value).inc()
    return render_job_view(session, job)


@router.post("/admin/jobs/{job_id}/retry", response_model=JobView, status_code=201)
def admin_retry_job(
    job_id: int,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> JobView:
    """Operator recovery (PRD §5.4): re-queue a terminal job as a new Job row.

    Bypasses POST /jobs dedup — a done job's transcript would otherwise short-
    circuit the re-run. Rejects non-terminal targets, and also rejects when
    any other job for the same video_id is already in flight, so we don't fork
    active work or double-spend on parallel retries. For `failed` jobs the
    original `error` is annotated with the new job id so GET /jobs/<old_id>
    points operators at the recovery; `done` jobs are left untouched because
    callers (and webhook consumers) treat `error != null` on a terminal row as
    a failure indicator — see `resummarize` which clears `error` on promotion.

    Transcription chain that cannot serve (#478): when the recovery will need
    transcription (no reusable partial transcript, the same check the worker
    makes before downloading) and every provider in
    `settings.transcribe_providers` would be skipped — breaker tripped with
    its cooldown running, or a half-open trial held by another job — the
    recovery job is still created (201) but with `not_before` set to the
    earliest moment a provider may take a call, and the worker does not claim
    it before then. A recovery that only re-runs the summary is queued at
    once. Every recovery also gets `defer_deadline` (now +
    `transcribe_recovery_max_wait_secs`): until then, a worker that finds the
    chain still unable to serve (a cooldown extended after this call, or a
    trial taken by a sibling recovery) puts the job back in the queue instead
    of failing it. A delayed recovery is a queued job, so the active-twin
    check below rejects a second retry with 409 naming the pending job, and
    the source job's `recovered as job N` marker is kept.
    """
    # SELECT ... FOR UPDATE serialises concurrent retries of the same row, so
    # two simultaneous calls can't both pass the status check and queue twin
    # recovery jobs (the loser blocks until we commit, then re-reads).
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    if job.acceptance_run_id is not None:
        raise HTTPException(status_code=409, detail="run a new acceptance scenario to retry this fixture")
    if job.status not in _TERMINAL:
        raise HTTPException(
            status_code=409,
            detail=(
                f"job {job_id} is {job.status.value} (non-terminal); "
                "retry is only allowed for done/failed jobs."
            ),
        )

    # Block forking when an earlier retry (or any /jobs submission) is already
    # in flight for the same video — operators retrying a terminal job twice
    # in a row would otherwise queue parallel pipelines and duplicate spend.
    active = session.scalar(
        select(Job)
        .where(Job.video_id == job.video_id, Job.status.in_(_ACTIVE), Job.id != job.id)
        .order_by(Job.id.desc())
    )
    if active is not None:
        delayed = ""
        if active.not_before is not None and active.not_before > dt.datetime.now(dt.UTC):
            delayed = f", pending until {active.not_before.isoformat()}"
        raise HTTPException(
            status_code=409,
            detail=(
                f"video_id {job.video_id} already has active job {active.id} "
                f"({active.status.value}{delayed}); cannot fork while in flight."
            ),
        )

    now = dt.datetime.now(dt.UTC)
    chain_wait_s = (
        transcribe_providers.chain_wait_for_settings(settings)
        if recovery_needs_transcription(session, job)
        else None
    )
    defer_deadline = now + dt.timedelta(seconds=settings.transcribe_recovery_max_wait_secs)
    # Never park a recovery past its deadline: at the deadline the worker must
    # be able to claim it and take the terminal path.
    not_before = (
        min(now + dt.timedelta(seconds=chain_wait_s), defer_deadline)
        if chain_wait_s is not None
        else None
    )

    # retry-bypass: this is an explicit operator recovery, not a fresh user
    # submission, so the daily Vast spend cap (enforced in create_job) is
    # intentionally skipped — gating recovery on rolling spend would block
    # incident response exactly when it's most needed.
    new_job = Job(
        url=job.url, video_id=job.video_id, status=JobStatus.queued,
        source=job.source, title=job.title, original_title=job.original_title,
        callback_url=job.callback_url,
        owner_subject=job.owner_subject, owner_email=job.owner_email,
        owner_display_name=job.owner_display_name,
        owner_id=job.owner_id,
        not_before=not_before,
        defer_deadline=defer_deadline,
    )
    session.add(new_job)
    session.flush()
    record_job_stage_start(session, new_job, JobStatus.queued)

    # Only annotate `error` on already-failed jobs. Writing to `error` on a
    # `done` row would flip a clean terminal state into one that looks failed
    # to any client (or webhook consumer) reading `error != null` as failure.
    if job.status == JobStatus.failed:
        marker = f"recovered as job {new_job.id}"
        job.error = f"{job.error}; {marker}" if job.error else marker

    session.commit()
    metrics.job_status_transitions.labels(status=JobStatus.queued.value).inc()
    wakeup.notify_job_queued()
    if not_before is not None:
        log.info(
            "admin retry delayed: no transcription provider can serve",
            extra={"job_id": new_job.id, "source_job_id": job.id,
                   "not_before": not_before.isoformat()},
        )
    return JobView(
        job_id=new_job.id, url=new_job.url, video_id=new_job.video_id,
        **_source_fields(new_job.url),
        status=new_job.status.value, callback_url=new_job.callback_url,
        not_before=new_job.not_before,
    )


@router.delete("/admin/jobs/{job_id}", status_code=204)
def admin_delete_job(
    job_id: int,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> Response:
    """Dismiss a terminal job (failed or done) from operator queues.

    Active jobs (queued/downloading/transcribing/summarizing) must be cancelled
    first via POST /admin/jobs/{id}/cancel — this endpoint refuses them with 409.

    For done jobs with a transcript, ondelete=CASCADE on jobs.id propagates to
    transcripts → transcript_share_links and to job_stage_events, so the job and
    all of its derived rows disappear together. DELETE /admin/transcripts/{id}
    converges on the same cascade for transcript-detail callers.
    """
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    if job.status in _ACTIVE:
        raise HTTPException(
            status_code=409,
            detail=(
                f"job {job_id} is {job.status.value}; cancel it first via "
                "POST /admin/jobs/{id}/cancel before deletion."
            ),
        )

    session.delete(job)
    session.commit()
    job_log_buffer.discard(job_id)
    return Response(status_code=204)


@router.delete("/admin/acceptance/jobs/{job_id}", status_code=204)
def delete_acceptance_job(
    job_id: int,
    request: Request,
    share_id: int | None = None,
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_admin_actor),
) -> Response:
    """Remove the run's fixture and only the records proven to belong to it."""
    trace = _acceptance_run_id(request)
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(status_code=404, detail="acceptance job not found")
    if job.acceptance_run_id != trace or job.correlation_id != trace:
        raise HTTPException(status_code=412, detail="job does not belong to this acceptance run")
    if job.status not in _TERMINAL:
        raise HTTPException(status_code=409, detail="acceptance job is still active")

    transcript = session.scalar(select(Transcript).where(Transcript.job_id == job.id).with_for_update())
    if transcript is not None:
        if transcript.acceptance_run_id != trace:
            raise HTTPException(status_code=412, detail="transcript does not belong to this acceptance run")
        # Holding the transcript row lock also prevents a concurrent insert of
        # a share via its foreign key while we validate and delete this job.
        links = session.scalars(select(TranscriptShareLink).where(
            TranscriptShareLink.transcript_id == transcript.id,
        ).with_for_update()).all()
        if any(link.id != share_id or link.label != trace or link.revoked_at is None for link in links):
            raise HTTPException(status_code=412, detail="transcript has an unexpected or active share link")

    session.delete(job)
    session.commit()
    job_log_buffer.discard(job_id)
    return Response(status_code=204)


# ----------------------------------------------------------------- ops endpoints
@router.get("/metrics", include_in_schema=False)
def get_metrics(session: Session = Depends(get_session)) -> Response:
    """Prometheus exposition. The queue-depth + rolling-spend gauges are
    sampled from the DB on every scrape — cheap, two small queries."""
    queue_depth = session.scalar(
        select(func.count()).select_from(Job).where(Job.status.in_(_ACTIVE))
    ) or 0
    metrics.worker_queue_depth.set(queue_depth)

    spend_24h = _recent_vast_spend_usd(session)
    cap = settings.daily_spend_cap_usd
    metrics.daily_spend_usd.set(spend_24h)
    metrics.daily_spend_cap_pct.set(metrics.compute_daily_spend_cap_pct(spend_24h, cap))

    body, ctype = metrics.export()
    return Response(content=body, media_type=ctype)


@router.get("/admin/backup-status")
def backup_status(_actor: Actor = Depends(require_operator_auth)) -> dict:
    """Read the heartbeat written by the scribe-backups sidecar (PRD §4.12).

    Cheap, file-based, no DB hit — designed for `curl -f` healthcheck polling.
    Returns 200 with `stale=true` (and `last_success_ts=null`) when the file
    is missing or unreadable so the endpoint itself stays observable; callers
    decide on alerting via the `stale` flag. The future /api/ops endpoint
    reads the same data via `ops._backup_heartbeat()` — keep the two in sync
    by sharing the helper rather than duplicating the logic.
    """
    return ops_helpers._backup_heartbeat()


def _backup_snapshot() -> BackupSnapshot:
    payload = backup_status()
    return BackupSnapshot(
        last_success_iso=payload.get("last_success_iso"),
        age_seconds=payload.get("age_seconds"),
        stale_after=int(payload["stale_after_seconds"]),
        stale=bool(payload["stale"]),
        path=str(payload["path"]),
    )


def _spend_series_14d(session: Session, now: dt.datetime) -> list[float]:
    today = now.date()
    start_day = today - dt.timedelta(days=13)
    start = dt.datetime.combine(start_day, dt.time.min, tzinfo=dt.UTC)
    end = dt.datetime.combine(today + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC)
    rows = session.execute(
        text(
            """
            SELECT (created_at AT TIME ZONE 'UTC')::date AS day,
                   COALESCE(SUM(vast_cost), 0) AS spend
            FROM transcripts
            WHERE created_at >= :start
              AND created_at < :end
              AND vast_cost IS NOT NULL
            GROUP BY 1
            ORDER BY 1
            """
        ),
        {"start": start, "end": end},
    ).all()
    by_day = {row[0]: float(row[1] or 0.0) for row in rows}
    return [round(by_day.get(start_day + dt.timedelta(days=i), 0.0), 4) for i in range(14)]


def _service_version() -> str:
    try:
        return f"v{importlib.metadata.version('scribe')}"
    except importlib.metadata.PackageNotFoundError:
        return "vunknown"


def _metric_freshness(timestamp: float, *, fresh_seconds: int) -> tuple[str, str]:
    if timestamp <= 0:
        return "no recent signal recorded", "warn"
    age = max(0, int(time.time() - timestamp))
    iso = dt.datetime.fromtimestamp(int(timestamp), tz=dt.UTC).isoformat(timespec="seconds")
    status = "ok" if age <= fresh_seconds else "warn"
    return f"last signal {iso} ({age}s ago)", status



USD_DISPLAY_RATES = {
    "USD": 1.0,
    "ILS": 3.7,
    "EUR": 0.92,
}


def _format_usd_display(value: float) -> str:
    currency = settings.display_currency.strip().upper()
    if currency not in USD_DISPLAY_RATES:
        currency = "ILS"
    converted = float(value) * USD_DISPLAY_RATES[currency]
    fraction_digits = 4 if abs(converted) < 0.1 else 2
    if currency == "ILS":
        return f"₪{converted:.{fraction_digits}f} ILS"
    if currency == "EUR":
        return f"€{converted:.{fraction_digits}f}"
    return f"${converted:.{fraction_digits}f}"

def _system_snapshot(
    *,
    backup: BackupSnapshot,
    worker_pool: WorkerPoolSnapshot,
    worker_active_count: int,
    spend_24h: float,
    daily_cap: float,
) -> list[SystemSnapshot]:
    """Cheap system rows for /api/ops.

    Keep this request-local: /api/ops is polled frequently by the SPA, so
    network and extra DB rollcall probes stay out of the hot path.
    """
    vast_pct = (spend_24h / daily_cap) if daily_cap > 0 else 0
    vast_status = "err" if vast_pct > 0.95 else "warn" if vast_pct > 0.85 else "ok"
    spend_label = _format_usd_display(spend_24h)
    cap_label = _format_usd_display(daily_cap)
    vast_value = (
        f"24h spend {spend_label} / {cap_label} cap"
        if daily_cap > 0
        else f"24h spend {spend_label} · cap disabled"
    )
    codex_value, codex_status = _metric_freshness(
        float(metrics.gauge_value(metrics.last_codex_success_timestamp)),
        fresh_seconds=3600,
    )
    vast_signal, vast_signal_status = _metric_freshness(
        float(metrics.gauge_value(metrics.last_vast_launch_timestamp)),
        fresh_seconds=24 * 3600,
    )
    if vast_signal_status != "ok" and vast_status == "ok":
        vast_status = vast_signal_status
        vast_value = f"{vast_value} · {vast_signal}"

    return [
        SystemSnapshot(label="scribe-service", value=_service_version(), status="ok"),
        SystemSnapshot(
            label="Worker",
            value=f"{worker_active_count}/{worker_pool.total} busy",
            status="ok" if worker_active_count < worker_pool.total else "warn",
        ),
        SystemSnapshot(label="Postgres", value="request query succeeded", status="ok"),
        SystemSnapshot(
            label="Backup",
            value=(
                f"stale · last success {_format_backup_age(backup.age_seconds)}"
                if backup.stale
                else f"fresh · last success {_format_backup_age(backup.age_seconds)}"
            ),
            status="err" if backup.stale else "ok",
        ),
        SystemSnapshot(label="Vast.ai", value=vast_value, status=vast_status),
        SystemSnapshot(label="codex CLI", value=codex_value, status=codex_status),
    ]


def _format_backup_age(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    if seconds < 90:
        return f"{seconds}s ago"
    if seconds < 7200:
        return f"{round(seconds / 60)}m ago"
    return f"{round(seconds / 3600)}h ago"


@router.get("/api/ops", response_model=OpsSnapshot)
def api_ops(
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(require_actor),
) -> OpsSnapshot:
    """One-shot JSON snapshot for the SPA Ops dashboard."""
    _no_store(response)
    now = dt.datetime.now(dt.UTC)
    since = now - dt.timedelta(days=1)
    jobs_recent = _actor_filter(select(Job).where(Job.created_at >= since), Job, actor).subquery()
    by_status = dict(session.execute(select(jobs_recent.c.status, func.count()).group_by(jobs_recent.c.status)).all())
    transcripts_recent = _actor_filter(
        select(Transcript).where(Transcript.created_at >= since),
        Transcript,
        actor,
    ).subquery()
    transcripts_done = session.scalar(
        select(func.count())
        .select_from(transcripts_recent)
        .where(transcripts_recent.c.summary_md.is_not(None))
    ) or 0
    transcripts_partial = session.scalar(
        select(func.count())
        .select_from(transcripts_recent)
        .where(transcripts_recent.c.summary_md.is_(None))
    ) or 0
    queue_depth = session.scalar(
        select(func.count()).select_from(_actor_filter(select(Job).where(Job.status.in_(_ACTIVE)), Job, actor).subquery())
    ) or 0
    active_workers = session.scalar(
        select(func.count()).select_from(
            _actor_filter(
                select(Job).where(
                    Job.status.in_((JobStatus.downloading, JobStatus.transcribing, JobStatus.summarizing))
                ),
                Job,
                actor,
            ).subquery()
        )
    ) or 0
    # DB-derived proxy for worker occupancy. It can lag real OS thread state
    # after a worker crash until retry/recovery updates the in-flight jobs.
    recent_failures_since = now - dt.timedelta(days=7)
    recent_failures = session.execute(
        _actor_filter(
            select(Job).where(
                Job.status == JobStatus.failed,
                Job.updated_at >= recent_failures_since,
            ),
            Job,
            actor,
        )
        .order_by(Job.updated_at.desc(), Job.id.desc())
        .limit(50)
    ).scalars().all()
    spend_24h = round(_vast_spend_usd_since(session, now - dt.timedelta(hours=24)), 4)
    spend_7d = round(_vast_spend_usd_since(session, now - dt.timedelta(days=7)), 4)
    spend_30d = round(_vast_spend_usd_since(session, now - dt.timedelta(days=30)), 4)
    backup = _backup_snapshot()
    worker_pool = WorkerPoolSnapshot(
        active=min(int(active_workers), settings.worker_concurrency),
        total=settings.worker_concurrency,
    )

    return OpsSnapshot(
        window_days=1,
        jobs_by_status={str(k.value if hasattr(k, "value") else k): int(v) for k, v in by_status.items()},
        transcripts_done=int(transcripts_done),
        transcripts_partial=int(transcripts_partial),
        queue_depth=int(queue_depth),
        vast_spend_24h=spend_24h,
        vast_spend_7d=spend_7d,
        vast_spend_30d=spend_30d,
        daily_spend_cap_usd=settings.daily_spend_cap_usd,
        spend_series_14d=_spend_series_14d(session, now),
        backup=backup,
        worker_pool=worker_pool,
        recent_failures=[
            RecentFailureSnapshot(
                id=job.id,
                video_id=job.video_id,
                url=job.url,
                error=job.error,
                updated_at=job.updated_at,
            )
            for job in recent_failures
        ],
        system=_system_snapshot(
            backup=backup,
            worker_pool=worker_pool,
            worker_active_count=int(active_workers),
            spend_24h=spend_24h,
            daily_cap=settings.daily_spend_cap_usd,
        ),
    )


@router.get("/admin/daily-report")
def daily_report(
    session: Session = Depends(get_session),
    _actor: Actor = Depends(require_operator_auth),
    days: int = Query(1, ge=1, le=30),
) -> dict:
    """Aggregate stats for the last N days (default 1). Intended for a small
    cron that POSTs the digest to Telegram — see README ops section."""
    since = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)

    by_status = dict(
        session.execute(
            select(Job.status, func.count())
            .where(Job.created_at >= since)
            .group_by(Job.status)
        ).all()
    )
    transcripts_done = session.scalar(
        select(func.count()).select_from(Transcript)
        .where(Transcript.created_at >= since, Transcript.summary_md.is_not(None))
    ) or 0
    transcripts_partial = session.scalar(
        select(func.count()).select_from(Transcript)
        .where(Transcript.created_at >= since, Transcript.summary_md.is_(None))
    ) or 0
    queue_depth = session.scalar(
        select(func.count()).select_from(Job).where(Job.status.in_(_ACTIVE))
    ) or 0

    vast_spend_window = _vast_spend_usd_since(session, since)
    rolling_24h_since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=24)
    vast_spend_24h = _vast_spend_usd_since(session, rolling_24h_since)

    return {
        "window_days": days,
        "since_iso": since.isoformat(timespec="seconds"),
        "jobs_by_status": {str(k.value if hasattr(k, "value") else k): int(v) for k, v in by_status.items()},
        "transcripts_done": int(transcripts_done),
        "transcripts_partial": int(transcripts_partial),
        "current_queue_depth": int(queue_depth),
        "vast_spend_usd_window": round(vast_spend_window, 4),
        "vast_spend_usd_rolling_24h": round(vast_spend_24h, 4),
        "daily_spend_cap_usd": settings.daily_spend_cap_usd,
    }
