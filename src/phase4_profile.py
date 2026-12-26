"""Explicit, fail-closed registration for the January shadow rehearsal."""

import json
import os
from datetime import date, datetime, time, timedelta

from src.phase4_schedule import (
    CLOUD_START,
    CLOUD_LAST,
    EXPANDED_START,
    EXPANDED_LAST,
    TIMES,
    instant,
)
from src.shadow_collection import SHADOW_NAMESPACE as NS

PROFILE = "expanded-19"
WARMUP = EXPANDED_START - timedelta(days=3)


def expanded() -> bool:
    """Never infer opt-in from the enabled flag or an expired start date."""
    env = os.environ
    name = env.get("PHASE4_SOURCE_PROFILE")
    if not name and env.get("GITHUB_ACTIONS") != "true":
        return False
    if (
        name != PROFILE
        or env.get("PHASE4_OPERATOR") != "cloud"
        or env.get("PHASE4_START_DATE") != str(EXPANDED_START)
        or env.get("PHASE4_WARMUP_DATE") != str(WARMUP)
        or env.get("PHASE4_SHADOW_ENABLED") != "true"
        or env.get("DELIVERY_DRY_RUN") != "true"
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("GITHUB_REPOSITORY") != "vickey-kapoor/Applied-AI-Dev-Digest"
    ):
        raise ValueError("Unauthorized shadow profile")
    return True


def window() -> tuple[date, date]:
    """Only offline replay can use the retired nine-source window."""
    if expanded():
        return EXPANDED_START, EXPANDED_LAST
    return CLOUD_START, CLOUD_LAST


def adapters():
    # Retry and stop runners intentionally have only the standard library.
    from src.fetchers.expanded_registry import expanded_adapters

    registry = expanded_adapters()
    if len(registry) != 19:
        raise ValueError("Unexpected shadow roster")
    return registry


def require_review(get, day: date, now: datetime, rows: dict) -> None:
    """Verify exact input membership before an immutable seal is written."""
    from src.collect_digest import collection_run_id
    from src.collection_runner import _key
    from src.collection_schedule import expected_collection_slots
    from src.collection_store import _decode_revision, _revision_key
    from src.daily_snapshot import _LOOKBACK
    from src.delivery_intent import _key as intent
    from src.pending_archive import _key as pending

    if get(intent(NS, day)) is not None or get(pending(NS, day)) is not None:
        raise ValueError("Unresolved shadow delivery")
    cutoff = instant(day, time(5))
    start = cutoff - _LOOKBACK
    slots = expected_collection_slots(start, cutoff, TIMES["collect"])
    names = sorted(adapters())
    revisions = set()
    for slot in slots:
        raw = get(_key(NS, collection_run_id(slot)))
        if not raw:
            raise ValueError("Missing manifest")
        manifest = json.loads(raw)
        header = manifest["run"]
        observations = manifest["observations"]
        if (
            header["sources"] != names
            or header["started_at"] != slot.isoformat()
            or set(observations) != set(names)
        ):
            raise ValueError("Unexpected shadow roster")
        for result in observations.values():
            observed = datetime.fromisoformat(result["observed_at"])
            if not slot <= observed <= now:
                raise ValueError("Invalid observation time")
            if result["status"] == "confirmed":
                revisions.update(result["revision_ids"])
            elif slot == slots[-1]:
                raise ValueError("Incomplete final sweep")
    expected = set()
    for revision in revisions:
        record = _decode_revision(get(_revision_key(NS, revision)), revision)
        if start <= datetime.fromisoformat(str(record["published_at"])) <= cutoff:
            expected.add(revision)
    if set(rows) != expected:
        raise ValueError("Review does not match collected evidence")
