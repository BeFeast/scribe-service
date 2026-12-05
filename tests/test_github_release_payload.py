import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "github_release_payload.py"
CHANGELOG = """\
# Changelog

## [v1.2.30] - 2026-06-03

- Fix a "quoted" title.

### Details

- Preserve nested headings and café.

## [v1.2.3] - 2026-06-02

- Do not include this in an adjacent release.

## [v1.0.0] - 2026-06-01

- First release."""


def extract(tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), tag], input=CHANGELOG, capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    ("tag", "body"),
    [
        ("v1.2.30", '- Fix a "quoted" title.\n\n### Details\n\n- Preserve nested headings and café.'),
        ("v1.2.3", "- Do not include this in an adjacent release."),
        ("v1.0.0", "- First release."),
    ],
)
def test_release_payload(tag: str, body: str) -> None:
    result = extract(tag)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"tag_name": tag, "name": tag, "body": body}


def test_missing_release_fails_without_payload() -> None:
    result = extract("v1.2.4")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "No changelog section for v1.2.4" in result.stderr
