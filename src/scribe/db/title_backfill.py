"""Normalize existing titles and summary source links; dry-run unless --apply.

Run after ``alembic upgrade head`` with SCRIBE_DATABASE_URL explicitly
selecting the intended database:

    uv run scribe-normalize-titles                 # report only, rolls back
    uv run scribe-normalize-titles --apply         # write the reported changes
    uv run scribe-normalize-titles --transcript-id 722 --apply

No download, LLM call, or transcript body rewrite is performed. The raw title
is kept in ``original_title`` whenever the display title changes.
"""
from __future__ import annotations

import argparse
import os
from collections import Counter
from collections.abc import Callable, Sequence

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from scribe.db.models import Job, Transcript
from scribe.db.titles import normalize_transcript_title
from scribe.pipeline.titles import normalize_title

_PREVIEW_LENGTH = 80


def _preview(value: str | None) -> str:
    """Bounded repr so a 1,200-character caption stays one readable line."""
    if value is None or len(value) <= _PREVIEW_LENGTH:
        return repr(value)
    return f"{value[:_PREVIEW_LENGTH]!r}… ({len(value)} chars)"


def backfill(
    session: Session,
    *,
    apply: bool = False,
    transcript_ids: Sequence[int] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Return the number of changed rows; commit only when ``apply`` is set."""
    kinds: Counter[str] = Counter()
    query = select(Transcript).order_by(Transcript.id)
    if transcript_ids:
        query = query.where(Transcript.id.in_(transcript_ids))
    for transcript in session.scalars(query):
        job = transcript.job
        before = (transcript.title, transcript.original_title, transcript.summary_md,
                  job.title, job.original_title)
        normalize_transcript_title(transcript, job)
        after = (transcript.title, transcript.original_title, transcript.summary_md,
                 job.title, job.original_title)
        if before == after:
            continue
        if before[0] != after[0]:
            kind = "title"
        elif before[2] != after[2]:
            kind = "source link only"
        else:
            kind = "job/metadata only"
        kinds[kind] += 1
        out(f"transcript {transcript.id} [{kind}]: {_preview(before[0])} -> {transcript.title!r}")
    # Also bound titles on queued/failed jobs that have no transcript yet.
    if not transcript_ids:
        for job in session.scalars(select(Job).where(~Job.transcript.has()).order_by(Job.id)):
            if job.title is None:
                continue
            title, _ = normalize_title(job.title, source_url=job.url)
            if title != job.title:
                kinds["job without transcript"] += 1
                out(f"job {job.id} [job without transcript]: {_preview(job.title)} -> {title!r}")
                job.original_title = job.original_title or job.title
                job.title = title
    if apply:
        session.commit()
    else:
        session.rollback()
    changed = sum(kinds.values())
    breakdown = ", ".join(f"{kind}: {count}" for kind, count in sorted(kinds.items())) or "none"
    if apply:
        out(f"Applied: {changed} changed rows ({breakdown})")
    else:
        out(f"Dry-run, nothing written: {changed} rows would change ({breakdown}). Re-run with --apply to write.")
    return changed


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="scribe-normalize-titles",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--apply", action="store_true", help="Write changes (default: dry-run report only)")
    parser.add_argument("--transcript-id", type=int, action="append", dest="transcript_ids",
                        help="Limit to this transcript (repeatable); skips transcript-less jobs")
    args = parser.parse_args(argv)
    url = os.environ.get("SCRIBE_DATABASE_URL")
    if not url:
        parser.error("Set SCRIBE_DATABASE_URL explicitly to select the target database")
    engine = create_engine(url)
    try:
        with Session(engine, autoflush=False) as session:
            backfill(session, apply=args.apply, transcript_ids=args.transcript_ids)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
