"""Pick the yt-dlp release the weekly bump workflow should move to.

Selection rules (unchanged intent of the original inline step):
- only final releases: dev, alpha, beta and rc versions are skipped;
- post-releases (e.g. ``2026.12.12.post1``) count as final and are eligible;
- releases with no files or with a yanked file are skipped;
- a release must have been on PyPI for at least ``--min-age-days`` days.

Prints ``current=…``, ``latest=…`` and ``bump=true|false`` lines, the format of
``$GITHUB_OUTPUT``. ``--pypi-json`` and ``--now`` make it side-effect free for
tests and dry runs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import urllib.request
from pathlib import Path

from packaging.version import InvalidVersion, Version

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
PIN_RE = re.compile(r'"yt-dlp\[default\]==([^"]+)"')


def current_pin(pyproject: str) -> str:
    match = PIN_RE.search(pyproject)
    if not match:
        raise SystemExit("yt-dlp[default]== pin not found in pyproject.toml")
    return match.group(1)


def pick_latest(releases: dict, now: dt.datetime, min_age_days: int = 3) -> str | None:
    cutoff = now - dt.timedelta(days=min_age_days)
    best: tuple[Version, str] | None = None
    for ver, files in releases.items():
        try:
            parsed = Version(ver)
        except InvalidVersion:
            continue
        if parsed.is_prerelease or parsed.is_devrelease:
            continue
        if not files or any(f.get("yanked") for f in files):
            continue
        uploaded = min(dt.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")) for f in files)
        if uploaded > cutoff:
            continue
        if best is None or parsed > best[0]:
            best = (parsed, ver)
    return best[1] if best else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pyproject", default="pyproject.toml")
    ap.add_argument("--pypi-json", help="read PyPI JSON from this file instead of the network")
    ap.add_argument("--now", help="ISO timestamp to use as 'now' (default: current UTC time)")
    ap.add_argument("--min-age-days", type=int, default=3)
    args = ap.parse_args(argv)

    current = current_pin(Path(args.pyproject).read_text())
    if args.pypi_json:
        data = json.loads(Path(args.pypi_json).read_text())
    else:
        with urllib.request.urlopen(PYPI_URL, timeout=30) as resp:
            data = json.load(resp)
    now = dt.datetime.fromisoformat(args.now) if args.now else dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)

    latest = pick_latest(data["releases"], now, args.min_age_days) or ""
    bump = bool(latest) and Version(latest) > Version(current)
    print(f"current={current}")
    print(f"latest={latest}")
    print(f"bump={'true' if bump else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
