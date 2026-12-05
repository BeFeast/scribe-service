"""Backfill defaults must be read-only and repeated writes must be idempotent."""
import runpy
from pathlib import Path

import pytest

from scribe.db import title_backfill
from scribe.db.models import Job, JobStatus, Transcript
from scribe.db.titles import normalize_transcript_title

backfill = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "normalize_titles.py"))["backfill"]


def test_backfill_dry_run_apply_and_repeat(db_session, capsys):
    raw = "A huge legacy caption " * 70
    job = Job(url="https://facebook.com/reel/backfill", video_id="titles:backfill", title=raw, status=JobStatus.done)
    orphan = Job(url="https://x.com/status/backfill", video_id="titles:orphan", title=raw, status=JobStatus.failed)
    db_session.add_all([job, orphan])
    db_session.flush()
    transcript = Transcript(job_id=job.id, video_id=job.video_id, title=raw, transcript_md="body",
                            summary_md='---\nsource: "[[huge]]"\n---\n## Shared memory')
    db_session.add(transcript)
    db_session.commit()
    assert backfill(db_session) >= 2
    assert "-> 'Shared memory'" in capsys.readouterr().out
    db_session.expire_all()
    assert transcript.title == job.title == orphan.title == raw
    assert transcript.original_title is None
    backfill(db_session, apply=True)
    db_session.expire_all()
    assert transcript.title == job.title == "Shared memory"
    assert transcript.original_title == job.original_title == orphan.original_title == raw
    assert len(orphan.title) <= 100
    assert 'source: "[[shared-memory]]"' in transcript.summary_md
    assert backfill(db_session, apply=True) == 0


def test_backfill_keeps_cleaned_youtube_titles_and_strips_x_author(db_session, capsys):
    youtube = [
        ("The full-length interview with Elon Musk", "The Economist"),
        ("The next 50 years: humanity, AI, power", "Yuval Noah Harari"),
    ]
    caption = "Andrej Karpathy just dropped…"
    x_title = f"Lunar - {caption}"
    rows = [
        ("https://youtu.be/abcdefghijk", "youtube", title, f"{title} | {author}", author)
        for title, author in youtube
    ] + [("https://x.com/Lunar/status/123", None, x_title, None, "Lunar")]
    transcripts = []
    for index, (url, platform, title, original_title, author) in enumerate(rows):
        job = Job(url=url, video_id=f"titles:no-regress-{index}", title=title,
                  original_title=original_title, status=JobStatus.done)
        transcript = Transcript(job=job, video_id=job.video_id, title=title, original_title=original_title,
                                author_name=author, source_platform=platform, transcript_md="body")
        db_session.add(transcript)
        transcripts.append(transcript)
    db_session.commit()

    ids = [transcript.id for transcript in transcripts]
    x_transcript = transcripts[-1]
    assert backfill(db_session, transcript_ids=ids) == 1
    assert capsys.readouterr().out.splitlines()[0] == f"transcript {ids[-1]} [title]: {x_title!r} -> {caption!r}"
    assert x_transcript.title == x_transcript.job.title == x_title

    assert backfill(db_session, apply=True, transcript_ids=ids) == 1
    for transcript, (_, _, title, original_title, _) in zip(transcripts[:-1], rows[:-1], strict=True):
        assert transcript.title == transcript.job.title == title
        assert transcript.original_title == transcript.job.original_title == original_title
    assert x_transcript.title == x_transcript.job.title == caption
    assert x_transcript.original_title == x_transcript.job.original_title == x_title
    assert backfill(db_session, apply=True, transcript_ids=ids) == 0


def test_script_wrapper_uses_the_packaged_command():
    assert backfill is title_backfill.backfill


def _seed(db_session, video_id, raw, summary_md):
    job = Job(url=f"https://facebook.com/reel/{video_id}", video_id=video_id, title=raw, status=JobStatus.done)
    db_session.add(job)
    db_session.flush()
    transcript = Transcript(job_id=job.id, video_id=video_id, title=raw, transcript_md="body", summary_md=summary_md)
    db_session.add(transcript)
    db_session.commit()
    return job, transcript


def test_report_is_bounded_categorised_and_scoped(db_session, capsys):
    caption = "Facebook caption about agents " * 50
    _, long_one = _seed(db_session, "titles:report-long", "12K views | " + caption + "| Facebook",
                        "---\nsource: \"[[x]]\"\n---\n## TL;DR\n## Основная идея")
    _, other = _seed(db_session, "titles:report-other", "Fine title", '---\nsource: "[[old-slug]]"\n---\n## A')
    assert backfill(db_session, transcript_ids=[long_one.id]) == 1
    out = capsys.readouterr().out
    assert f"transcript {long_one.id} [title]" in out
    assert f"transcript {other.id}" not in out
    assert "chars)" in out and caption not in out  # raw caption is previewed, not dumped
    assert "Dry-run, nothing written: 1 rows would change (title: 1)" in out
    db_session.expire_all()
    assert long_one.original_title is None

    assert backfill(db_session) >= 2
    out = capsys.readouterr().out
    assert f"transcript {other.id} [source link only]" in out


def test_cli_requires_explicit_database_and_defaults_to_dry_run(monkeypatch, capsys):
    monkeypatch.delenv("SCRIBE_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit):
        title_backfill.main([])
    assert "SCRIBE_DATABASE_URL" in capsys.readouterr().err

    seen = {}
    monkeypatch.setenv("SCRIBE_DATABASE_URL", "sqlite://")
    monkeypatch.setattr(title_backfill, "backfill", lambda session, **kw: seen.update(kw) or 0)
    title_backfill.main(["--transcript-id", "722"])
    assert seen == {"apply": False, "transcript_ids": [722]}
    title_backfill.main(["--apply"])
    assert seen["apply"] is True


def test_jobs_without_transcript_only_clean_stored_display_title(db_session):
    cleaned = Job(url="https://x.com/example/status/123", video_id="titles:cleaned", title="A caption",
                  original_title="Jane Doe - A caption", status=JobStatus.failed)
    legacy = Job(url="https://m.facebook.com/reel/123", video_id="titles:legacy", title="12 views | A caption",
                 status=JobStatus.failed)
    ordinary = Job(url="https://youtu.be/abcdefghijk", video_id="titles:ordinary",
                   title="How to run ads | Facebook", status=JobStatus.failed)
    db_session.add_all([cleaned, legacy, ordinary])
    db_session.commit()

    report = []
    backfill(db_session, apply=True, out=report.append)
    assert not any(f"job {cleaned.id} " in line or f"job {ordinary.id} " in line for line in report)
    assert cleaned.title == legacy.title == "A caption"
    assert cleaned.original_title == "Jane Doe - A caption"
    assert legacy.original_title == "12 views | A caption"
    assert ordinary.title == "How to run ads | Facebook"


@pytest.mark.parametrize("url,platform,raw,expected", [
    ("https://x.com/example/status/123", None, "Jane Doe - A caption | X #tags #news", "A caption"),
    ("https://example.com/redirect", "twitter", "Jane Doe - " + "Long caption " * 12, "A useful heading"),
    ("https://youtu.be/abcdefghijk", None, "Jane Doe - Why ads work | Facebook", "Jane Doe - Why ads work | Facebook"),
])
def test_normalize_transcript_title_repeat_apply(url, platform, raw, expected):
    job = Job(url=url, title=raw)
    transcript = Transcript(job=job, title=raw, source_platform=platform, author_name="Jane Doe",
                            summary_md='---\nsource: "[[old]]"\n---\n## A useful heading')

    normalize_transcript_title(transcript, job)
    assert transcript.title == job.title == expected
    assert job.original_title == transcript.original_title == (raw if expected != raw else None)
    before = (transcript.title, transcript.original_title, transcript.summary_md, job.title, job.original_title)
    normalize_transcript_title(transcript, job)
    assert (transcript.title, transcript.original_title, transcript.summary_md, job.title, job.original_title) == before
