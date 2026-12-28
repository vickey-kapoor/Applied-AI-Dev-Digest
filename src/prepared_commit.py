"""Send a brief with the same code that prepared it.

Delivery renders the brief again and refuses any difference. A change merged
between 05:00 and 07:30 could therefore block a good brief. The delivery job runs
this before it installs anything:

    python3 -m src.prepared_commit

It moves the checkout from main to the commit that prepared today's brief. That
commit must already be part of main. In every other case the checkout stays where
it is, and delivery makes its usual checks. Standard library only.
"""

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from src.constants import MORNING_NAMESPACE
from src.daily_snapshot import _CHICAGO
from src.failure_notes import describe
from src.preparation_state import read_preparation

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def current_commit(root: Path = ROOT) -> str | None:
    """Return the commit of this checkout, or None when git cannot tell."""
    try:
        return _git(root, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None


def use_prepared_commit(now: datetime, root: Path = ROOT) -> dict:
    """Check out the commit that prepared today's ready brief."""
    prepared = read_preparation(MORNING_NAMESPACE, now.astimezone(_CHICAGO).date())
    if prepared is None or prepared["status"] != "ready":
        return {"code": "main", "reason": "no_ready_brief"}
    commit = prepared.get("code_commit")
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        return {"code": "main", "reason": "no_recorded_commit"}
    # Stored data must never select code that was not merged.
    _git(root, "merge-base", "--is-ancestor", commit, "HEAD")
    _git(root, "checkout", "--quiet", "--detach", commit)
    return {"code": commit}


def main() -> None:
    try:
        report = use_prepared_commit(datetime.now(timezone.utc))
    except Exception as error:
        # Delivery still verifies the brief itself, so main is a safe fallback.
        report = {"code": "main", "reason": describe(error)}
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
