"""Collect one scheduled slot into isolated shadow state."""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone
from urllib.parse import urlsplit

from src.collection_schedule import expected_collection_slots

SHADOW_NAMESPACE = "digest-shadow-v1"
SHADOW_COLLECTION_TIMES = tuple(time(hour) for hour in range(0, 24, 4))
_TRIGGER_DELAY = timedelta(hours=2)

# GitHub emits the original UTC cron expression with a scheduled event.
# Central's offset determines which expression describes the current slot.
_UTC_TRIGGERS = {
    "0 1,5,9,13,17,21 * * *": frozenset({1, 5, 9, 13, 17, 21}),
    "0 2,6,10,14,18,22 * * *": frozenset({2, 6, 10, 14, 18, 22}),
}


def scheduled_shadow_slot(created_at: datetime, schedule: str) -> datetime | None:
    """Infer a Chicago slot from the original run creation time and cron.

    GitHub supplies the cron expression but no exact occurrence timestamp.
    The result stays stable across retries and does not prove a heavily
    delayed run's original intent. The collector records actual observation
    times independently of the scheduled slot.
    """
    if created_at.utcoffset() is None:
        raise ValueError("Workflow creation time must include a timezone")
    if schedule not in _UTC_TRIGGERS:
        raise ValueError("Unexpected shadow collection schedule")

    created_at = created_at.astimezone(timezone.utc)
    slots = expected_collection_slots(
        created_at - _TRIGGER_DELAY, created_at, SHADOW_COLLECTION_TIMES
    )
    return next((slot for slot in slots if slot.hour in _UTC_TRIGGERS[schedule]), None)


def _shadow_environment() -> dict[str, str]:
    url = os.environ.get("SHADOW_KV_REST_API_URL", "").strip()
    token = os.environ.get("SHADOW_KV_REST_API_TOKEN", "").strip()
    endpoint = urlsplit(url)
    if (
        not token
        or endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("Isolated shadow Redis configuration is required")
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "KV_REST_API_URL": url,
        "KV_REST_API_TOKEN": token,
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def main(*, clock: Callable[[], datetime] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--created-at", required=True, help="GitHub run creation time")
    parser.add_argument(
        "--schedule", required=True, help="Scheduled UTC cron expression"
    )
    args = parser.parse_args()
    if os.environ.get("SHADOW_COLLECTION_ENABLED") != "true":
        print(json.dumps({"status": "disabled"}))
        return 0

    try:
        slot = scheduled_shadow_slot(
            datetime.fromisoformat(args.created_at), args.schedule
        )
        if slot is None:
            print(json.dumps({"status": "not_expected_slot"}))
            return 0
        runtime = _now() if clock is None else clock()
        if runtime.utcoffset() is None:
            raise ValueError("Runtime clock must include a timezone")
        if runtime > slot + _TRIGGER_DELAY:
            print(json.dumps({"status": "stale_slot"}))
            return 1
        environment = _shadow_environment()
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "src.collect_digest",
                "--namespace",
                SHADOW_NAMESPACE,
                "--scheduled-for",
                slot.isoformat(),
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        summary = json.loads(result.stdout)
        if not isinstance(summary, dict):
            raise ValueError("Expected a collection summary")
    except (ValueError, OSError):
        print(
            json.dumps({"status": "failed", "reason": "shadow_collection_unavailable"})
        )
        return 1
    print(json.dumps(summary, sort_keys=True))
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
