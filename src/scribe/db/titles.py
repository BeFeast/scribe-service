"""Shared title write-back for worker, resummarize, and explicit backfills."""
from __future__ import annotations

from scribe.db.models import Job, Transcript
from scribe.pipeline.titles import normalize_title, summary_heading, summary_source


def normalize_transcript_title(transcript: Transcript, job: Job | None = None) -> None:
    """Update the display title without restoring previously stripped metadata."""
    raw = transcript.original_title or transcript.title
    # The preserved raw value makes the long-title flag reproducible on retries
    # without adding separate persisted state that could drift out of sync.
    source_job = job if job is not None else transcript.job
    normalized, was_long = normalize_title(
        raw, author=transcript.author_name, platform=transcript.source_platform,
        source_url=source_job.url if source_job is not None else None,
    )
    title = (summary_heading(transcript.summary_md) if was_long else None) or normalized
    if transcript.title and len(title) > len(transcript.title) and transcript.title in raw:
        title = transcript.title
    if raw != title and transcript.original_title is None:
        transcript.original_title = raw
    transcript.title = title
    transcript.summary_md = summary_source(transcript.summary_md, title)
    if job is not None:
        if job.original_title is None and raw != title:
            job.original_title = raw
        job.title = title
