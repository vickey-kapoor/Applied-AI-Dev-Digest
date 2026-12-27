"""Decide what happens after a failed daily run: retry once, or tell the owner.

A retry needs proof that nothing was sent. main.py takes the daily claim before
it contacts Telegram and only ever deletes it after a proven non-delivery, so a
readable store without today's claim is that proof. Anything else (a held claim,
an unreadable store, an outcome waiting for publication) is never retried.

The retry is an ordinary run. The schedule guard and the delivery claim decide
again, so a wrong verdict here still cannot send a second digest.

Two workflows use this module because no job may hold both the live secrets and
the right to start workflows:

  assess   in daily-news.yml, holds the secrets, writes `retry=true|false`
  restart  in retry-digest.yml, holds no secret, starts the approved retry

Standard library only, so it still works when installing dependencies failed.
"""

import json
import os
import subprocess
import sys
from datetime import date

from src.digest_claim import (
    CLAIM_TTL_SECONDS,
    KNOWN_STATUSES,
    STATUS_DELIVERED,
    STATUS_PRE_DELIVERY_FAILED,
    can_send_today,
    claim_key,
)
from src.kv_client import kv_get_raw, kv_set, kv_set_if_absent
from src.logger import get_logger
from src.owner_alert import send_alert
from src.schedule_guard import is_due, load_state, now_local
from src.staged_record import staged_for

logger = get_logger(__name__)

WORKFLOW = "daily-news.yml"
# The artifact that carries an approved retry to the job allowed to start it. The
# attempt number follows, because a rerun keeps the artifacts of earlier attempts.
RETRY_ARTIFACT = "digest-retry"

ABSENT = "absent"
UNREADABLE = "unreadable"

RETRY = "retry"
NOTHING = "nothing"

ALERTS = {
    "not_sent": (
        "There is no digest yet for {day}. The run failed, and nothing was sent. "
        "It has already been retried, or a retry wasn't safe. A later hourly check may still send it."
    ),
    "uncertain": (
        "The digest for {day} may or may not have reached you, because Telegram's answer was unclear. "
        "It won't be sent again. Please check this chat for it."
    ),
    "unknown": (
        "The digest run for {day} failed, and the delivery record can't be read, "
        "so I can't tell whether it was sent. It wasn't retried. Please check this chat for it."
    ),
    "sent_not_saved": (
        "The digest for {day} was sent, but a later step failed and its record may not be saved. "
        "It won't be sent twice."
    ),
    "quiet_not_saved": (
        "There was nothing to send for {day}, but a later step failed and that record may not be saved."
    ),
}


def claim_state(day: str) -> str:
    """Return the day's claim status, `absent`, or `unreadable`."""
    try:
        raw = kv_get_raw(claim_key(day))
        if raw is None:
            return ABSENT
        status = json.loads(raw)["status"]
        return status if status in KNOWN_STATUSES else UNREADABLE
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not read the delivery claim (%s)", type(exc).__name__)
        return UNREADABLE


def _take_retry(day: str) -> bool:
    """True for the one failed run a day that may be retried."""
    try:
        if not can_send_today() or staged_for(day):
            return False
        return kv_set_if_absent(
            f"digest:retry:{day}",
            {"run": os.getenv("GITHUB_RUN_ID", "")},
            CLAIM_TTL_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Not retrying: %s", type(exc).__name__)
        return False


def decide(day: str, send_outcome: str) -> str:
    """Return `retry`, `nothing`, or the name of an alert for a failed run.

    `day` is the local date on which the run started. `send_outcome` is how the
    workflow's send step ended, and is empty when the step was never reached.
    """
    if load_state().get("last_daily_date", "") >= day:
        # Main already holds the day's outcome, so nothing is left to recover.
        return NOTHING
    now = now_local()
    today = day == now.date().isoformat()
    ahead = today and not is_due("daily", now, load_state())
    state = claim_state(day)
    if state == UNREADABLE:
        return NOTHING if ahead else "unknown"
    if state == STATUS_DELIVERED:
        return "sent_not_saved"
    if state not in (ABSENT, STATUS_PRE_DELIVERY_FAILED):
        return "uncertain"
    if send_outcome == "success":
        # The day was decided. Another run would pay for the ranking again.
        return "quiet_not_saved"
    if ahead:
        # Nothing was sent and the day's own run is still to come.
        return NOTHING
    if today and state == ABSENT and _take_retry(day):
        return RETRY
    return "not_sent"


def _tell_owner(kind: str, day: str) -> None:
    """Send each kind of alert once a day, however many hourly runs fail."""
    key = f"digest:alert:{day}:{kind}"
    try:
        if kv_get_raw(key) is not None:
            logger.info("The owner already has this alert")
            return
    except Exception as exc:  # noqa: BLE001
        # A repeated alert is better than a missing one.
        logger.warning("Could not check earlier alerts (%s)", type(exc).__name__)
    run = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    when = date.fromisoformat(day).strftime("%d-%b-%Y")
    send_alert(f"{ALERTS[kind].format(day=when)}\n\nRun: {run}")
    try:
        kv_set(key, {"run": os.environ["GITHUB_RUN_ID"]}, CLAIM_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record the alert (%s)", type(exc).__name__)


def assess() -> None:
    day = os.getenv("RUN_DAY", "") or now_local().date().isoformat()
    verdict = decide(day, os.getenv("SEND_OUTCOME", ""))
    logger.info("Failed run on %s: %s", day, verdict)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"retry={'true' if verdict == RETRY else 'false'}", file=output)
    if verdict in ALERTS:
        _tell_owner(verdict, day)


def _api(*args: str) -> str:
    return subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True, timeout=60
    ).stdout


def restart() -> None:
    """Start one ordinary run if this failed attempt approved it. Never forced."""
    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions"
    approval = f"{RETRY_ARTIFACT}-{int(os.environ['FAILED_RUN_ATTEMPT'])}"
    found = json.loads(
        _api(f"{repo}/runs/{os.environ['FAILED_RUN_ID']}/artifacts?name={approval}")
    )
    if not any(artifact["name"] == approval for artifact in found["artifacts"]):
        logger.info("The failed run did not approve a retry")
        return
    _api("-X", "POST", f"{repo}/workflows/{WORKFLOW}/dispatches", "-f", "ref=main")
    logger.info("Started the retry")


def main() -> int:
    commands = {"assess": assess, "restart": restart}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print("usage: python -m src.digest_recovery {assess|restart}", file=sys.stderr)
        return 2
    commands[sys.argv[1]]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
