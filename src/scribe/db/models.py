"""ORM models — jobs + transcripts (SQLAlchemy 2.0 style)."""
from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import JSON, Boolean, DateTime, Enum, Float, ForeignKey, Integer, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class JobStatus(StrEnum):
    queued = "queued"
    downloading = "downloading"
    transcribing = "transcribing"
    summarizing = "summarizing"
    # Uploads only (#408): after summarize, the uploaded source is transcoded
    # to a downscaled archival copy and pushed to R2. A soft state — the
    # transcript + summary are already persisted, so an archive failure never
    # sends the job to `failed`. YouTube/URL jobs never enter this state.
    archiving = "archiving"
    done = "done"
    failed = "failed"


class ShareTargetKind(StrEnum):
    page = "page"
    summary_markdown = "summary_markdown"
    transcript_markdown = "transcript_markdown"
    # Agent/AI-friendly plain-text transcript with a short metadata header
    # (#489). Served as text/plain, or text/markdown via the `.md` suffix.
    ai_transcript = "ai_transcript"


class AppConfig(Base):
    """Runtime config overlay. Values are stored as text and parsed by Settings."""

    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Owner(Base):
    """Authorization owner for jobs/transcripts."""

    __tablename__ = "owners"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    users: Mapped[list[User]] = relationship(back_populates="owner", cascade="all, delete-orphan")
    jobs: Mapped[list[Job]] = relationship(back_populates="owner")
    transcripts: Mapped[list[Transcript]] = relationship(back_populates="owner")


class User(Base):
    """Local product authorization row mapped from a Clerk user."""

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("clerk_subject", name="uq_users_clerk_subject"),
        UniqueConstraint("primary_email", name="uq_users_primary_email"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("owners.id", ondelete="CASCADE"), nullable=False, index=True
    )
    clerk_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    primary_email: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    role: Mapped[str] = mapped_column(Text, nullable=False, default="user")
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    owner: Mapped[Owner] = relationship(back_populates="users")
    extension_tokens: Mapped[list[ExtensionToken]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class ExtensionToken(Base):
    """Scoped token for Chrome extension submits. Only a SHA-256 hash is stored."""

    __tablename__ = "extension_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_extension_tokens_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="extension_tokens")


ACCEPTANCE_JOB_SOURCE = "acceptance"


class Job(Base):
    """One video-summary request. Dedup is by video_id against completed transcripts."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    video_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, name="job_status"),
        nullable=False,
        default=JobStatus.queued,
        index=True,
    )
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Per-job pipeline toggles (#296, mobile Capture sheet). Defaults match the
    # pre-#296 behavior — always summarize, always deliver the webhook — so
    # existing rows backfilled by the migration and callers that omit the
    # fields are unaffected.
    summarize: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    notify: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # Optional per-job override of the active summarizer prompt template; NULL
    # means "use the configured active prompt".
    summary_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    vast_instance_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    destroy_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Earliest time the worker may claim this queued job (#478). Set by the
    # operator retry, and by the worker when it puts a recovery back in the
    # queue, while no transcription provider can serve, so the recovery waits
    # out the cooldown instead of failing at once. NULL = now.
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set on operator recoveries only (#478): until this time the worker
    # defers the job (back to queued, new `not_before`) instead of failing it
    # when every transcription provider would be skipped. NULL = never defer.
    defer_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Optional webhook target — scribe POSTs the final JobView JSON to
    # this URL on terminal status (done|failed). NULL = poll-only client.
    callback_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Correlation ID propagated from API ingress (inbound X-Request-ID or
    # generated) so every pipeline stage log line + webhook delivery can be
    # traced back to the originating request (#357).
    correlation_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    acceptance_run_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_subject: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    owner_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("owners.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    transcript: Mapped[Transcript | None] = relationship(
        back_populates="job", uselist=False, cascade="all, delete-orphan"
    )
    owner: Mapped[Owner | None] = relationship(back_populates="jobs")
    stage_events: Mapped[list[JobStageEvent]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="JobStageEvent.started_at"
    )


class Transcript(Base):
    """The product of a completed job: transcript + summary + metadata. Source of truth.

    A transcript may be **partial** — `summary_md IS NULL` — after a successful
    whisper run whose summary step failed. Partial rows let the worker retry just
    the summary on the next attempt instead of re-running GPU transcription.
    `summary_md` flips to a non-NULL string once codex returns successfully.
    """

    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    # Set only when the worker produces a fresh transcript for an acceptance
    # run. Unlike job_id, this is never reassigned when a later job resumes work.
    acceptance_run_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    video_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    original_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_md: Mapped[str] = mapped_column(Text, nullable=False)
    # NULL = partial (whisper done, summary pending or failed).
    summary_md: Mapped[str | None] = mapped_column(Text, nullable=True)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lang: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Estimated Vast.ai spend for this transcribe job in USD. Populated by
    # whisper_client.TranscribeResult.vast_cost; NULL when whisper ran
    # outside the metered path (warm pool, mock, etc).
    vast_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Which transcription provider produced this transcript (see
    # scribe.pipeline.transcribe_providers): "vast" (GPU), "openai" (hosted
    # API), "local-whisper" (CPU), etc. NULL for legacy rows written before
    # the fallback chain existed.
    transcribe_provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Timed segments `[{start, end, text, speaker?}]` (seconds) from the
    # provider, when it returned timings. NULL for legacy rows and providers
    # without timings. See scribe.pipeline.segments.
    transcript_segments: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True, deferred=True)
    # ElevenLabs credits this transcription consumed (estimated from billed
    # audio duration); input to the monthly Scribe credit cap. NULL otherwise.
    transcribe_credits: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Video author / channel metadata captured from yt-dlp info-dict, surfaced
    # in summary frontmatter and the SPA Properties panel.
    author_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_handle: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Source platform key (youtube, instagram, twitter, tiktok, ...) derived
    # from yt-dlp extractor_key; lowercased, stable for filtering/icons.
    source_platform: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_subject: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    owner_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Archival media copy for uploaded sources (#408). NULL for URL/YouTube
    # jobs, which never archive. `media_object_key` is the R2 object key
    # (retrieval via presigned URL only, GET /transcripts/{id}/media);
    # `media_error` records a soft archive failure so the transcript stays
    # usable while a retry sweep re-attempts the transcode/upload.
    media_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    media_content_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    media_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_shortlink: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_shortlink: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("owners.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    job: Mapped[Job] = relationship(back_populates="transcript")
    owner: Mapped[Owner | None] = relationship(back_populates="transcripts")
    share_links: Mapped[list[TranscriptShareLink]] = relationship(
        back_populates="transcript", cascade="all, delete-orphan"
    )


class TranscriptShareLink(Base):
    """Managed, revocable public access token for transcript-derived content."""

    __tablename__ = "transcript_share_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True, index=True)
    token_hint: Mapped[str] = mapped_column(Text, nullable=False)
    transcript_id: Mapped[int] = mapped_column(
        ForeignKey("transcripts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_kind: Mapped[ShareTargetKind] = mapped_column(
        Enum(ShareTargetKind, name="share_target_kind"),
        nullable=False,
    )
    created_by: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    recipient_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Successful public fetches of this link (#489). NOT NULL with a server
    # default so the atomic `access_count + 1` UPDATE never sees NULL.
    access_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    transcript: Mapped[Transcript] = relationship(back_populates="share_links")


class JobStageEvent(Base):
    """Persisted lifecycle timing for one job pipeline stage."""

    __tablename__ = "job_stage_events"
    __table_args__ = (
        UniqueConstraint("job_id", "stage", name="uq_job_stage_events_job_stage"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    job: Mapped[Job] = relationship(back_populates="stage_events")


class ElevenLabsCreditEntry(Base):
    """Durable ElevenLabs credit ledger (one row per transcription attempt).

    A row is written as `reserved` with the estimate before the upload, under
    a Postgres advisory lock, so concurrent workers cannot spend the same
    headroom; it becomes `charged` with the billed credits (or `released`
    with 0) when the attempt ends. Rows are independent of transcripts, so
    deleting a transcript or a failed later slice never hides spend from the
    monthly cap.
    """

    __tablename__ = "elevenlabs_credit_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    estimate: Mapped[int] = mapped_column(Integer, nullable=False)
    credits: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
