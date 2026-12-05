#!/usr/bin/env python3
"""EventHunter: monitor Austrian event-management & hospitality job feeds.

Thin entrypoint around ``jobs.py`` preconfigured for ``companies-events.json``,
``events.sqlite3``, and ``digests/events-digest-YYYY-MM-DD.md``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Sequence

import jobs

DEFAULT_EVENTS_CONFIG = Path("companies-events.json")
DEFAULT_EVENTS_DB = Path("events.sqlite3")


def _has_flag(argv: Sequence[str], flag: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in argv)


def build_argv(argv: Sequence[str] | None = None) -> list[str]:
    """Prepend event-search defaults unless the caller overrides them."""
    user_args = list(argv) if argv is not None else []
    if any(arg in {"-h", "--help", "--version"} for arg in user_args):
        return user_args

    defaults: list[str] = []
    if not _has_flag(user_args, "--config"):
        defaults.extend(["--config", str(DEFAULT_EVENTS_CONFIG)])
    if not _has_flag(user_args, "--db"):
        defaults.extend(["--db", str(DEFAULT_EVENTS_DB)])
    if not _has_flag(user_args, "--output") and not _has_flag(
        user_args, "--write-watchlist"
    ):
        digest_date = datetime.now(jobs.VIENNA).date().isoformat()
        output = jobs.DEFAULT_DIGEST_DIR / f"events-digest-{digest_date}.md"
        defaults.extend(["--output", str(output)])
    return defaults + user_args


def main(argv: Sequence[str] | None = None) -> int:
    import sys

    raw = sys.argv[1:] if argv is None else list(argv)
    return jobs.main(build_argv(raw))


if __name__ == "__main__":
    raise SystemExit(main())
