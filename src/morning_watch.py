"""Check at about 07:10 that the last repair before the 07:30 digest worked.

    python3 -m src.morning_watch

Run it from a clock other than the one that starts the morning jobs. If that
scheduler stops, no job runs, so no job can report a problem. This reads only
GitHub's list of runs. It cannot send, spend, or start anything.

It prints one line of JSON. `alert` is the text for the "Alert the owner"
workflow, or null when the owner has nothing to hear. Exit codes: 0 nothing to
report, 1 send the alert.
"""

import json
import subprocess
from collections.abc import Callable
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from src.failure_notes import describe

REPOSITORY = "vickey-kapoor/Applied-AI-Dev-Digest"
_CHICAGO = ZoneInfo("America/Chicago")
# The scheduler starts the recovery at 06:30. Allow for its clock.
_RECOVERY_FROM = time(6, 25)

ALERTS = {
    "never_started": (
        "The 6:30 step of this morning's digest never started, so the 7:30 step "
        "may not start either. Please check the scheduler."
    ),
    "unfinished": (
        "The 6:30 step of this morning's digest is still running at the 7:10 check. "
        "There may be no digest at 7:30."
    ),
    "failed": (
        "The 6:30 step of this morning's digest failed. There may be no digest at 7:30."
    ),
    "unknown": (
        "The 7:10 check couldn't read this morning's runs, so I can't tell whether "
        "the 7:30 digest is ready."
    ),
}


def _runs(workflow: str) -> list[dict]:
    reply = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{REPOSITORY}/actions/workflows/{workflow}/runs?per_page=50",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    runs: list[dict] = json.loads(reply.stdout)["workflow_runs"]
    return runs


def _since_recovery(runs: list[dict], now: datetime) -> list[dict]:
    """Return today's runs from the recovery onwards, newest first."""
    today = now.astimezone(_CHICAGO).date()
    opens = datetime.combine(today, _RECOVERY_FROM, _CHICAGO)
    found = [
        run
        for run in runs
        if opens <= datetime.fromisoformat(run["created_at"]) <= now
        and run["head_branch"] == "main"
    ]
    return sorted(found, key=lambda run: run["created_at"], reverse=True)


def check(now: datetime, read_runs: Callable[[str], list[dict]] = _runs) -> dict:
    """Say whether the recovery that guards today's brief finished well."""
    recoveries = [
        run
        for run in _since_recovery(read_runs("morning.yml"), now)
        if run["display_title"] == "morning recover"
    ]
    if not recoveries:
        return {"status": "never_started", "alert": ALERTS["never_started"]}
    last = recoveries[0]
    if last["status"] != "completed":
        status = "unfinished"
    elif last["conclusion"] == "success":
        return {"status": "ready", "alert": None}
    elif last["conclusion"] == "skipped":
        # Every job waits for the sender switch, so the morning path is off.
        return {"status": "sender_inactive", "alert": None}
    else:
        status = "failed"
        if any(
            run["conclusion"] == "success"
            for run in _since_recovery(read_runs("morning-recover-alert.yml"), now)
        ):
            return {"status": status, "alert": None, "already_alerted": True}
    return {"status": status, "alert": f"{ALERTS[status]}\n\nRun: {last['html_url']}"}


def main() -> int:
    try:
        report = check(datetime.now(timezone.utc))
    except Exception as error:
        report = {
            "status": "unknown",
            "alert": ALERTS["unknown"],
            "error": describe(error),
        }
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["alert"] is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
