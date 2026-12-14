"""Release selection of the weekly yt-dlp bump workflow (#538)."""

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ytdlp_latest.py"
sys.path.insert(0, str(ROOT / "scripts"))

import ytdlp_latest  # noqa: E402

NOW = dt.datetime(2026, 12, 14, 5, 17, tzinfo=dt.UTC)


def _files(day: str, *, yanked: bool = False) -> list[dict]:
    return [{"upload_time_iso_8601": f"{day}T00:00:00.000000Z", "yanked": yanked}]


def _pick(releases: dict) -> str | None:
    return ytdlp_latest.pick_latest(releases, NOW)


def test_post_release_does_not_crash_and_is_eligible():
    # The 2026-12-14 run died on int("post1").
    releases = {
        "2026.12.6": _files("2026-12-06"),
        "2026.12.12": _files("2026-12-10"),
        "2026.12.12.post1": _files("2026-12-10"),
    }
    assert _pick(releases) == "2026.12.12.post1"


def test_historic_post_releases_on_pypi_do_not_crash():
    # What actually broke run 468: PyPI still lists 2021.1.15.post1 and
    # 2021.1.24.post1, and 2026.12.12 was not yet 3 days old.
    releases = {
        "2021.1.15.post1": _files("2021-01-15"),
        "2021.1.24.post1": _files("2021-01-24"),
        "2026.12.6": _files("2026-12-06"),
        "2026.12.12": [{"upload_time_iso_8601": "2026-12-13T00:16:42.807052Z", "yanked": False}],
        "2026.12.13.232732.dev0": _files("2026-12-13"),
    }
    assert _pick(releases) == "2026.12.6"


def test_stable_newest_old_enough_wins():
    releases = {
        "2026.11.30": _files("2026-11-30"),
        "2026.12.6": _files("2026-12-06"),
        "2026.12.13": _files("2026-12-13"),  # younger than 3 days
    }
    assert _pick(releases) == "2026.12.6"


def test_young_post_release_falls_back_to_its_base():
    releases = {
        "2026.12.12": _files("2026-12-10"),
        "2026.12.12.post1": _files("2026-12-13"),
    }
    assert _pick(releases) == "2026.12.12"


@pytest.mark.parametrize("ver", ["2027.1.1.dev0", "2027.1.1rc1", "2027.1.1b2", "2027.1.1a1"])
def test_pre_and_dev_releases_skipped(ver):
    releases = {"2026.12.6": _files("2026-12-06"), ver: _files("2026-12-01")}
    assert _pick(releases) == "2026.12.6"


def test_yanked_empty_and_invalid_skipped():
    releases = {
        "2026.12.6": _files("2026-12-06"),
        "2026.12.9": _files("2026-12-09", yanked=True),
        "2026.12.10": [],
        "not-a-version": _files("2026-12-01"),
    }
    assert _pick(releases) == "2026.12.6"


def test_numeric_not_lexical_ordering():
    releases = {"2026.9.30": _files("2026-09-30"), "2026.10.1": _files("2026-10-01")}
    assert _pick(releases) == "2026.10.1"


def test_nothing_eligible():
    assert _pick({"2026.12.13": _files("2026-12-13")}) is None


def _run(tmp_path: Path, pin: str, releases: dict) -> dict:
    (tmp_path / "pyproject.toml").write_text(f'dependencies = [\n    "yt-dlp[default]=={pin}",\n]\n')
    (tmp_path / "pypi.json").write_text(json.dumps({"releases": releases}))
    out = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--pyproject",
            str(tmp_path / "pyproject.toml"),
            "--pypi-json",
            str(tmp_path / "pypi.json"),
            "--now",
            NOW.isoformat(),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


def test_cli_outputs_bump_for_post_release(tmp_path):
    releases = {"2026.12.6": _files("2026-12-06"), "2026.12.12.post1": _files("2026-12-10")}
    assert _run(tmp_path, "2026.12.6", releases) == {
        "current": "2026.12.6",
        "latest": "2026.12.12.post1",
        "bump": "true",
    }


def test_cli_reads_post_release_pin_and_no_bump_when_current(tmp_path):
    releases = {"2026.12.12": _files("2026-12-10"), "2026.12.12.post1": _files("2026-12-10")}
    assert _run(tmp_path, "2026.12.12.post1", releases) == {
        "current": "2026.12.12.post1",
        "latest": "2026.12.12.post1",
        "bump": "false",
    }


def test_cli_no_bump_when_nothing_eligible(tmp_path):
    out = _run(tmp_path, "2026.12.6", {"2026.12.13": _files("2026-12-13")})
    assert out == {"current": "2026.12.6", "latest": "", "bump": "false"}


def test_workflow_uses_script():
    wf = (ROOT / ".github" / "workflows" / "ytdlp-bump.yml").read_text()
    assert "scripts/ytdlp_latest.py" in wf
    assert "int(p) for p in ver.split" not in wf
