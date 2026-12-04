"""Small SQL query helpers shared by API, web views and the worker."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from scribe.db.models import Job, Transcript


def escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards so user-supplied `%` / `_` match literally."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def find_partial_transcript(
    session: Session,
    video_id: str,
    owner_subject: str | None = None,
    owner_id: int | None = None,
) -> Transcript | None:
    """Return the most recent partial transcript (whisper done, summary missing)
    for this video_id, or None.

    The worker's resume decision: when it finds one, a job skips download and
    transcription and only re-runs the summary step.
    """
    stmt = select(Transcript).where(
        Transcript.video_id == video_id,
        Transcript.summary_md.is_(None),
        Transcript.acceptance_run_id.is_(None),
    )
    if owner_id is not None:
        stmt = stmt.where(Transcript.owner_id == owner_id)
    if owner_subject:
        stmt = stmt.where(Transcript.owner_subject == owner_subject)
    return session.scalar(stmt.order_by(Transcript.id.desc()))


def recovery_needs_transcription(session: Session, job: Job) -> bool:
    """Whether a recovery of `job` will reach the transcription chain.

    Same lookup the worker runs before downloading (`find_partial_transcript`
    for the job's video and owner): with a reusable partial transcript the
    recovery only re-runs the summary, so transcription breakers cannot
    affect it.
    """
    return find_partial_transcript(session, job.video_id, job.owner_subject, job.owner_id) is None
