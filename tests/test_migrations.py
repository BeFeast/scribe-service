"""Migration regression test: full upgrade chain on a fresh DB, then downgrade.

Catches the silent-noop class of bug where a new revision is added but never
actually runs against a fresh DB — wrong `down_revision`, duplicate revision
id, or an `upgrade()` body that no-ops. Each such bug would let
`alembic upgrade head` exit 0 while leaving the schema short a column.

Requires SCRIBE_TEST_DATABASE_URL (same as other DB-coupled tests). Skipped
locally when unset; CI provides a Postgres service.

Isolation note: this test runs against a dedicated `{base}_migrations`
Postgres database that the fixture CREATEs and DROPs around the test. It
deliberately does NOT touch the shared test DB used by `conftest.engine`,
because that fixture is session-scoped and runs `Base.metadata.create_all`
exactly once — wiping its DB mid-session (under e.g. pytest-randomly or
explicit ordering) would cascade missing-table failures into unrelated
`db_session` tests.
"""
from __future__ import annotations

import pathlib

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _admin_engine(base_url):
    """Engine against the maintenance `postgres` DB — required to issue
    CREATE/DROP DATABASE, since you cannot drop a DB you are connected to."""
    admin_url = base_url.set(database="postgres")
    return create_engine(admin_url, future=True, isolation_level="AUTOCOMMIT")


def _drop_database(admin_eng, name: str) -> None:
    with admin_eng.connect() as conn:
        # Terminate leftover sessions before DROP — a failed prior run can
        # leave one behind, and DROP DATABASE refuses while connections exist.
        conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) "
                "FROM pg_stat_activity "
                "WHERE datname = :db AND pid <> pg_backend_pid()"
            ),
            {"db": name},
        )
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))


@pytest.fixture()
def fresh_db_url(test_database_url, monkeypatch):
    """Create a dedicated `{base}_migrations` Postgres DB for this test only,
    yield its URL, and drop the DB on teardown.

    Why a separate DB: the session-scoped `engine` fixture in conftest.py
    runs `Base.metadata.create_all` once per session against the main test
    DB. If this fixture wiped that DB, every later `db_session` test would
    fail with missing-table errors whenever ordering put migration tests
    after the first DB-coupled test (e.g. pytest-randomly).
    """
    from scribe.config import settings

    base_url = make_url(test_database_url)
    if not base_url.database:
        pytest.skip("SCRIBE_TEST_DATABASE_URL has no database name")
    migration_db = f"{base_url.database}_migrations"
    migration_url = base_url.set(database=migration_db)
    migration_url_str = migration_url.render_as_string(hide_password=False)

    admin_eng = _admin_engine(base_url)
    try:
        # IF EXISTS guards against leftovers from a prior crashed run.
        _drop_database(admin_eng, migration_db)
        with admin_eng.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{migration_db}"'))

        # env.py reads settings.database_url at command time — see the
        # comment in _alembic_config for why this monkeypatch is the
        # actual URL propagation mechanism.
        monkeypatch.setattr(settings, "database_url", migration_url_str)
        try:
            yield migration_url_str
        finally:
            _drop_database(admin_eng, migration_db)
    finally:
        admin_eng.dispose()


def _alembic_config(url: str):
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    # NOTE: migrations/env.py runs `config.set_main_option("sqlalchemy.url",
    # settings.database_url)` on every alembic command invocation, so the
    # line below is overwritten before each upgrade/downgrade. URL
    # propagation actually relies on the monkeypatch in `fresh_db_url`.
    # Kept here as a belt-and-suspenders default for any future code path
    # that reads the config without going through env.py.
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _table_names(eng) -> set[str]:
    return set(inspect(eng).get_table_names())


def _column_names(eng, table: str) -> set[str]:
    return {col["name"] for col in inspect(eng).get_columns(table)}


def test_alembic_full_chain_on_fresh_db(fresh_db_url):
    """upgrade head must land jobs + transcripts with every column added by
    every revision in the chain; downgrade base must take the schema back to
    empty. Naming each column (and each nullable change) explicitly is the
    point — a silently-skipped revision surfaces here as a clear
    AssertionError instead of a downstream NoSuchColumn at runtime."""
    from alembic import command

    cfg = _alembic_config(fresh_db_url)
    eng = create_engine(fresh_db_url, future=True)
    try:
        assert _table_names(eng) == set(), "fresh_db_url must yield an empty schema"

        command.upgrade(cfg, "head")

        tables = _table_names(eng)
        assert "jobs" in tables, f"upgrade head did not create jobs (got {tables})"
        assert "transcripts" in tables, f"upgrade head did not create transcripts (got {tables})"
        assert "job_stage_events" in tables, (
            "upgrade head did not create job_stage_events — "
            "revision e4f5a6b7c801 likely silent-noop'd"
        )
        assert "app_config" in tables, f"upgrade head did not create app_config (got {tables})"
        assert "owners" in tables, f"upgrade head did not create owners (got {tables})"
        assert "users" in tables, f"upgrade head did not create users (got {tables})"
        assert "extension_tokens" in tables, f"upgrade head did not create extension_tokens (got {tables})"
        assert "elevenlabs_credit_ledger" in tables, "revision n8o9p0q1r011 did not create the credit ledger"
        assert "transcript_share_links" in tables, (
            "upgrade head did not create transcript_share_links — "
            "revision f2a3b4c5d602 likely silent-noop'd"
        )

        app_config_cols = _column_names(eng, "app_config")
        assert {"key", "value", "updated_at"}.issubset(app_config_cols), (
            "app_config columns missing after upgrade head — "
            "revision e2f4a6b8c901 likely silent-noop'd"
        )

        jobs_cols = _column_names(eng, "jobs")
        for table in ("jobs", "transcripts"):
            columns = {c["name"]: c for c in inspect(eng).get_columns(table)}
            for name in ("original_title", "acceptance_run_id"):
                assert columns[name]["nullable"]
                assert str(columns[name]["type"]) == "TEXT"
        assert "callback_url" in jobs_cols, (
            "jobs.callback_url missing after upgrade head — "
            "revision d1e3f4a5b603 (PR #6) likely silent-noop'd"
        )
        assert "title" in jobs_cols, (
            "jobs.title missing after upgrade head — "
            "revision a1b2c3d4e5f6 likely silent-noop'd"
        )
        assert {"owner_subject", "owner_email", "owner_display_name"} <= jobs_cols, (
            "jobs owner columns missing after upgrade head — "
            "revision f6a7b8c9d012 likely silent-noop'd"
        )
        assert "owner_id" in jobs_cols, "jobs.owner_id missing after auth ownership migration"
        assert "not_before" in jobs_cols, (
            "jobs.not_before missing after upgrade head — "
            "revision o9p0q1r2s012 likely silent-noop'd"
        )
        assert "defer_deadline" in jobs_cols, (
            "jobs.defer_deadline missing after upgrade head — "
            "revision o9p0q1r2s012 likely silent-noop'd"
        )

        transcripts_cols = _column_names(eng, "transcripts")
        assert "vast_cost" in transcripts_cols, (
            "transcripts.vast_cost missing after upgrade head — "
            "revision c8b2e5f3a402 likely silent-noop'd"
        )
        assert "short_description" in transcripts_cols, (
            "transcripts.short_description missing after upgrade head — "
            "revision f3a9b7c2d104 likely silent-noop'd"
        )
        assert {"owner_subject", "owner_email", "owner_display_name"} <= transcripts_cols, (
            "transcripts owner columns missing after upgrade head — "
            "revision f6a7b8c9d012 likely silent-noop'd"
        )
        assert "owner_id" in transcripts_cols, (
            "transcripts.owner_id missing after auth ownership migration"
        )
        assert {"transcript_segments", "transcribe_credits"} <= transcripts_cols, (
            "transcripts segments/credits missing after upgrade head — "
            "revision n8o9p0q1r011 likely silent-noop'd"
        )

        users_cols = _column_names(eng, "users")
        assert {
            "owner_id",
            "clerk_subject",
            "primary_email",
            "display_name",
            "role",
            "disabled",
            "created_at",
            "updated_at",
        } <= users_cols, "users table missing auth columns"

        # Revision a7c1d3e4f201 relaxes transcripts.summary_md to nullable.
        # Asserting column presence alone would miss a silent-noop of that
        # revision (the column existed already with NOT NULL) — check the
        # nullable flag explicitly.
        summary_md_col = next(
            (c for c in inspect(eng).get_columns("transcripts") if c["name"] == "summary_md"),
            None,
        )
        assert summary_md_col is not None, (
            "transcripts.summary_md missing after upgrade head — "
            "revision a7c1d3e4f201 likely silent-noop'd"
        )
        assert summary_md_col["nullable"], (
            "transcripts.summary_md should be nullable after upgrade head — "
            "revision a7c1d3e4f201 likely silent-noop'd"
        )

        stage_cols = _column_names(eng, "job_stage_events")
        assert {"job_id", "stage", "started_at", "finished_at"} <= stage_cols, (
            "job_stage_events missing expected columns — "
            "revision e4f5a6b7c801 likely silent-noop'd"
        )

        share_cols = _column_names(eng, "transcript_share_links")
        assert {
            "token_hash",
            "token_hint",
            "transcript_id",
            "target_kind",
            "created_by",
            "expires_at",
            "revoked_at",
            "label",
            "recipient_note",
        } <= share_cols, (
            "transcript_share_links missing expected columns — "
            "revision f2a3b4c5d602 likely silent-noop'd"
        )
        assert {"access_count", "last_accessed_at"} <= share_cols, (
            "transcript_share_links missing access tracking columns — "
            "revision k5l6m7n8o908 likely silent-noop'd"
        )
        access_count_col = next(
            c for c in inspect(eng).get_columns("transcript_share_links") if c["name"] == "access_count"
        )
        assert not access_count_col["nullable"], "access_count must be NOT NULL (k5l6m7n8o908)"
        assert access_count_col["default"] is not None, "access_count needs a server default (k5l6m7n8o908)"
        with eng.connect() as conn:
            share_kinds = set(
                conn.execute(text("SELECT unnest(enum_range(NULL::share_target_kind))::text")).scalars()
            )
        assert "ai_transcript" in share_kinds, (
            "share_target_kind missing ai_transcript — revision k5l6m7n8o908 likely silent-noop'd"
        )

        command.downgrade(cfg, "base")

        # alembic_version may or may not be retained depending on alembic
        # version; either way no app tables must remain.
        remaining = _table_names(eng) - {"alembic_version"}
        assert remaining == set(), f"downgrade base left tables behind: {remaining}"
    finally:
        eng.dispose()


def test_owner_migration_backfills_existing_rows_from_app_config(fresh_db_url):
    from alembic import command

    cfg = _alembic_config(fresh_db_url)
    eng = create_engine(fresh_db_url, future=True)
    try:
        command.upgrade(cfg, "a1b2c3d4e5f6")
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO jobs (id, url, video_id, status) "
                    "VALUES (1, 'https://youtu.be/backfillmig1', 'backfillmig1', 'done')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO transcripts "
                    "(id, job_id, video_id, title, transcript_md, summary_md) "
                    "VALUES (1, 1, 'backfillmig1', 'Backfill', 'body', 'summary')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO app_config (key, value) VALUES "
                    "('default_owner_subject', 'default-owner'), "
                    "('default_owner_email', 'default@example.test')"
                )
            )

        command.upgrade(cfg, "head")

        with eng.connect() as conn:
            job_owner = conn.execute(text("SELECT owner_subject, owner_email FROM jobs WHERE id = 1")).one()
            transcript_owner = conn.execute(
                text("SELECT owner_subject, owner_email FROM transcripts WHERE id = 1")
            ).one()
        assert tuple(job_owner) == ("default-owner", "default@example.test")
        assert tuple(transcript_owner) == ("default-owner", "default@example.test")
    finally:
        eng.dispose()


def test_original_title_migration_preserves_legacy_rows(fresh_db_url):
    from alembic import command

    cfg = _alembic_config(fresh_db_url)
    eng = create_engine(fresh_db_url, future=True)
    try:
        command.upgrade(cfg, "i3j4k5l6m706")
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO jobs (id, url, video_id, status, title) "
                              "VALUES (1, 'https://facebook.com/reel/722', 'facebook:722', 'done', 'Caption')"))
            conn.execute(text("INSERT INTO transcripts (job_id, video_id, title, transcript_md) "
                              "VALUES (1, 'facebook:722', 'Caption', 'body')"))
        command.upgrade(cfg, "head")
        with eng.connect() as conn:
            for table in ("jobs", "transcripts"):
                assert tuple(conn.execute(text(f"SELECT title, original_title FROM {table}")).one()) == ("Caption", None)
                conn.execute(text(f"UPDATE {table} SET original_title = 'Raw caption'"))
            conn.commit()
        command.downgrade(cfg, "i3j4k5l6m706")
        for table in ("jobs", "transcripts"):
            assert "original_title" not in _column_names(eng, table)
        with eng.connect() as conn:
            assert conn.execute(text("SELECT title FROM transcripts")).scalar_one() == "Caption"
    finally:
        eng.dispose()


def test_ai_transcript_share_kind_migration_round_trip(fresh_db_url):
    """k5l6m7n8o908: existing links get access_count 0 on upgrade; downgrade
    drops ai_transcript links and rebuilds the enum without the label while
    keeping the other links."""
    from alembic import command

    cfg = _alembic_config(fresh_db_url)
    eng = create_engine(fresh_db_url, future=True)
    try:
        command.upgrade(cfg, "j4k5l6m7n807")
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO jobs (id, url, video_id, status) "
                    "VALUES (1, 'https://youtu.be/aimig111111', 'aimig111111', 'done')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO transcripts (id, job_id, video_id, title, transcript_md) "
                    "VALUES (1, 1, 'aimig111111', 'AI migration', 'body')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO transcript_share_links "
                    "(id, token_hash, token_hint, transcript_id, target_kind, created_by) "
                    "VALUES (1, 'hash-page', 'hintpage', 1, 'page', 'test')"
                )
            )

        command.upgrade(cfg, "k5l6m7n8o908")
        with eng.begin() as conn:
            assert conn.execute(text("SELECT access_count FROM transcript_share_links WHERE id = 1")).scalar() == 0
            conn.execute(
                text(
                    "INSERT INTO transcript_share_links "
                    "(id, token_hash, token_hint, transcript_id, target_kind, created_by) "
                    "VALUES (2, 'hash-ai', 'hintai', 1, 'ai_transcript', 'test')"
                )
            )
            conn.execute(
                text(
                    "UPDATE transcript_share_links SET access_count = access_count + 1, "
                    "last_accessed_at = now() WHERE id = 2"
                )
            )
            assert conn.execute(text("SELECT access_count FROM transcript_share_links WHERE id = 2")).scalar() == 1

        command.downgrade(cfg, "j4k5l6m7n807")
        with eng.connect() as conn:
            kinds = set(conn.execute(text("SELECT unnest(enum_range(NULL::share_target_kind))::text")).scalars())
            ids = set(conn.execute(text("SELECT id FROM transcript_share_links")).scalars())
        assert kinds == {"page", "summary_markdown", "transcript_markdown"}
        assert ids == {1}
        assert {"access_count", "last_accessed_at"}.isdisjoint(_column_names(eng, "transcript_share_links"))
    finally:
        eng.dispose()
