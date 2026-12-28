"""Tell the owner in the digest's chat when a morning delivery run ends badly.

Runs after a failed delivery step, inside the job that already holds the chat's
credentials. It sends a labelled alert through src/owner_alert.py. It cannot
send a story, retry one, or touch the delivery claim.

Standard library only, so it still works when installing dependencies failed.
"""

import os
from datetime import datetime
from zoneinfo import ZoneInfo

from src.kv_client import kv_get_raw, kv_set
from src.logger import get_logger
from src.owner_alert import send_alert

logger = get_logger(__name__)

_DAY_SECONDS = 2 * 24 * 60 * 60

ALERTS = {
    "missed": (
        "There is no digest for {day}. Nothing was sent, and it is too late to send one."
    ),
    "uncertain": (
        "The digest for {day} may or may not have reached you, because Telegram's "
        "answer was unclear. It won't be sent again. Please check this chat for it."
    ),
    "sent_not_saved": (
        "The digest for {day} was sent, but its record isn't saved yet. The archive "
        "run at 8:15 tries again. It won't be sent twice."
    ),
    "quiet_not_saved": (
        "There was nothing to send for {day}, but that record isn't saved yet. The "
        "archive run at 8:15 tries again."
    ),
    "not_sent": (
        "This run did not send the digest for {day} ({status}). The backup run at "
        "7:45 can still send it. If nothing arrives by 8:00, there is none today."
    ),
    "unknown": (
        "The delivery run for {day} failed, and I can't tell whether it sent the "
        "digest. It is only tried again with proof that nothing was sent. Please "
        "check this chat for it."
    ),
}

_KINDS = {
    "missed": "missed",
    "ambiguous_delivery": "uncertain",
    "delivered": "sent_not_saved",
    "already_delivered": "sent_not_saved",
    "skipped": "quiet_not_saved",
    # This run is certain that it sent nothing. Everything else stays unknown.
    **dict.fromkeys(
        (
            "archive_unsettled",
            "credentials_unavailable",
            "invalid_payload",
            "invalid_evidence",
            "invalid_preparation",
            "invalid_record",
            "missing_preparation",
            "not_ready",
            "proven_non_delivery",
            "unsupported_verifier",
        ),
        "not_sent",
    ),
}


def alert(status: str, now: datetime) -> None:
    """Send each kind of alert once a day, although two runs can fail alike."""
    day = now.astimezone(ZoneInfo("America/Chicago")).date()
    kind = _KINDS.get(status, "unknown")
    key = f"digest:alert:{day.isoformat()}:morning:{kind}"
    try:
        if kv_get_raw(key) is not None:
            logger.info("The owner already has this alert")
            return
    except Exception as error:
        # A repeated alert is better than a missing one.
        logger.warning("Could not check earlier alerts (%s)", type(error).__name__)
    run = (
        f"https://github.com/{os.environ['GITHUB_REPOSITORY']}"
        f"/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    )
    text = ALERTS[kind].format(day=day.strftime("%d-%b-%Y"), status=status)
    send_alert(f"{text}\n\nRun: {run}")
    try:
        kv_set(key, {"run": os.environ["GITHUB_RUN_ID"]}, _DAY_SECONDS)
    except Exception as error:
        logger.warning("Could not record the alert (%s)", type(error).__name__)


if __name__ == "__main__":
    alert(os.environ.get("DELIVERY_STATUS", ""), datetime.now(ZoneInfo("UTC")))
