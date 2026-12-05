"""Compatibility wrapper for ``scribe-normalize-titles`` (dry-run unless --apply).

The implementation lives in ``scribe.db.title_backfill`` so it also ships in
the container image, where ``scripts/`` is not copied.
"""
from __future__ import annotations

from scribe.db.title_backfill import backfill, main

__all__ = ["backfill", "main"]

if __name__ == "__main__":
    main()
