"""Run one scheduled collection slot and emit a redacted summary."""

import argparse
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone

from src.collection_runner import SourceAdapter, run_collection
from src.fetchers.blog_adapter import curated_blog_adapters

_SOURCE_STATES = {
    "confirmed",
    "degraded",
    "fetch_failed",
    "evidence_failed",
    "storage_failed",
    "superseded",
}


def _slot_time(scheduled_for: datetime) -> str:
    if scheduled_for.utcoffset() is None:
        raise ValueError("Scheduled collection time must include a timezone")
    return scheduled_for.astimezone(timezone.utc).isoformat()


def collection_run_id(scheduled_for: datetime) -> str:
    """Identify a blog collection slot by its scheduled instant in UTC."""
    return "blogs:" + _slot_time(scheduled_for)


def collect_digest(
    namespace: str,
    scheduled_for: datetime,
    *,
    adapters: Mapping[str, SourceAdapter] | None = None,
) -> dict:
    """Collect the approved sources using the same manifest on slot retries."""
    if not namespace.strip():
        raise ValueError("Collection namespace is required")
    scheduled_at = _slot_time(scheduled_for)
    run_id = collection_run_id(scheduled_for)
    if adapters is None:
        adapters = curated_blog_adapters()
    if not adapters:
        raise ValueError("Collection source registry is empty")

    manifest = run_collection(
        namespace, run_id, datetime.fromisoformat(scheduled_at), adapters
    )
    summaries = {}
    observations = manifest["observations"]
    for source in sorted(adapters):
        if source not in observations:
            summaries[source] = {"status": "pending", "attempted": 0, "failed": 0}
            continue
        observation = observations[source]
        status, attempted, failed = (
            observation["status"],
            observation["attempted"],
            observation["failed"],
        )
        if (
            status not in _SOURCE_STATES
            or type(attempted) is not int
            or type(failed) is not int
            or not 0 <= failed <= attempted
        ):
            raise ValueError("Invalid collection observation")
        summaries[source] = {
            "status": status,
            "attempted": attempted,
            "failed": failed,
        }

    return {
        "run_id": run_id,
        "scheduled_at": scheduled_at,
        "status": "confirmed"
        if all(item["status"] == "confirmed" for item in summaries.values())
        else "incomplete",
        "sources": summaries,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument(
        "--scheduled-for",
        required=True,
        help="Scheduled instant in ISO 8601 with an offset",
    )
    args = parser.parse_args()

    try:
        scheduled_for = datetime.fromisoformat(args.scheduled_for)
        _slot_time(scheduled_for)
    except ValueError:
        parser.error("--scheduled-for must be an ISO 8601 timestamp with an offset")

    original_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        summary = collect_digest(args.namespace, scheduled_for)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        print(json.dumps({"status": "failed", "reason": "collection_run_unavailable"}))
        return 1
    finally:
        logging.disable(original_level)

    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["status"] == "confirmed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
