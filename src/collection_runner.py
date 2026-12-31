"""Run independent source adapters and persist their progress in Redis."""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from functools import partial

from src.failure_notes import note
from src.kv_client import kv_compare_and_set_keep_ttl, kv_get_raw, kv_set_if_absent
from src.source_collection import CollectionResult, SourcePage, collect_source

SourceAdapter = Callable[[datetime, str | None], SourcePage]
_RETENTION_SECONDS = 7 * 24 * 60 * 60
_LOOKBACK = timedelta(hours=72)
_MAX_WRITE_ATTEMPTS = 4


def _key(namespace: str, run_id: str) -> str:
    identity = json.dumps([namespace, run_id])
    return "collection:run:" + hashlib.sha256(identity.encode()).hexdigest()


def read_run(namespace: str, run_id: str) -> dict | None:
    """Return current source coverage and confirmed revision IDs for this run."""
    raw = kv_get_raw(_key(namespace, run_id))
    return None if raw is None else json.loads(raw)


def _keep_earlier_evidence(previous: dict | None, latest: dict) -> dict | None:
    """Add what an earlier degraded attempt read. None means nothing is new.

    `first_observed` keeps the original times, so a retry after the cutoff does
    not withdraw evidence that was read before it.
    """
    if previous is None or previous["status"] != "degraded":
        return latest
    known = {
        **dict.fromkeys(previous["revision_ids"], previous["observed_at"]),
        **previous.get("first_observed", {}),
    }
    merged = {**latest, "first_observed": known}
    if latest["status"] == "confirmed":
        return merged
    revisions = list(dict.fromkeys([*known, *latest["revision_ids"]]))
    if latest["status"] != "degraded" or len(revisions) == len(known):
        return None
    return {**merged, "revision_ids": revisions}


def _persist(key: str, header: dict, result: CollectionResult) -> None:
    observation = asdict(result)
    observation["observed_at"] = result.observed_at.isoformat()
    if observation["skipped"] is None:
        del observation["skipped"]
    for _ in range(_MAX_WRITE_ATTEMPTS):
        raw = kv_get_raw(key)
        if raw is None:
            raise RuntimeError("Collection run expired before writing an observation")
        manifest = json.loads(raw)
        if manifest["run"] != header:
            raise ValueError("Stored collection run configuration differs")
        observations = manifest["observations"]
        if observations.get(result.source, {}).get("status") == "confirmed":
            return
        merged = _keep_earlier_evidence(observations.get(result.source), observation)
        if merged is None:
            return
        observations[result.source] = merged
        if kv_compare_and_set_keep_ttl(key, raw, manifest):
            return
    raise RuntimeError("Collection run changed during every write attempt")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def run_collection(
    namespace: str,
    run_id: str,
    started_at: datetime,
    adapters: Mapping[str, SourceAdapter],
) -> dict:
    """Collect each unfinished source with a fixed lookback and persist progress.

    The adapter receives the inclusive start of the replay window and the
    current Redis cursor. It must replay that window even if the cursor changed
    after a crash between the checkpoint and manifest writes. The acquisition
    completion time makes late retries ineligible for an earlier cutoff.
    """
    if started_at.utcoffset() is None:
        raise ValueError("Collection start must include a timezone")
    started_at = started_at.astimezone(timezone.utc)
    window_start = started_at - _LOOKBACK
    header = {
        "started_at": started_at.isoformat(),
        "window_start": window_start.isoformat(),
        "sources": sorted(adapters),
    }
    key = _key(namespace, run_id)
    kv_set_if_absent(key, {"run": header, "observations": {}}, _RETENTION_SECONDS)

    for source, adapter in adapters.items():
        manifest = read_run(namespace, run_id)
        if manifest is None or manifest["run"] != header:
            raise ValueError("Stored collection run configuration differs")
        if manifest["observations"].get(source, {}).get("status") == "confirmed":
            continue
        try:
            result = collect_source(
                namespace, source, _now(), partial(adapter, window_start)
            )
        except (OSError, ValueError, RuntimeError) as error:
            note(error, source)
            result = CollectionResult(source, _now(), "storage_failed")
        _persist(key, header, replace(result, observed_at=_now()))

    manifest = read_run(namespace, run_id)
    if manifest is None or manifest["run"] != header:
        raise ValueError("Stored collection run configuration differs")
    return manifest
