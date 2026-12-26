"""Freeze the evidence available at a daily preparation cutoff."""

import json
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src.collection_store import _hash, _utc, read_revision
from src.kv_client import kv_get_raw, kv_set_if_absent

_CHICAGO = ZoneInfo("America/Chicago")
_SNAPSHOT_TTL = 7 * 24 * 60 * 60
_LOOKBACK = timedelta(hours=72)


def _key(namespace: str, day: date) -> str:
    return f"collection:{_hash(namespace)}:snapshot:{day.isoformat()}"


def _decode_snapshot(raw: str | None, day: date) -> dict | None:
    if raw is None:
        return None
    snapshot = json.loads(raw)
    if (
        snapshot["day"] != day.isoformat()
        or _hash(json.dumps(snapshot["inputs"], sort_keys=True)) != snapshot["id"]
    ):
        raise ValueError("Daily snapshot inconsistent")
    return snapshot


def read_snapshot(namespace: str, day: date) -> dict | None:
    """Replay only immutable revisions. Missing evidence fails instead of falling back."""
    snapshot = _decode_snapshot(kv_get_raw(_key(namespace, day)), day)
    if snapshot is not None:
        for revision in snapshot["inputs"]["revisions"]:
            read_revision(namespace, revision)
    return snapshot


def freeze_snapshot(
    namespace: str,
    cutoff: datetime,
    observations: dict[str, datetime],
    coverage: dict[str, str],
    policy_version: str,
) -> dict:
    """Persist the first complete snapshot and reuse it on subsequent attempts.

    Observations map committed revision IDs to their first collection times.
    The caller supplies the planned cutoff so a delayed runner cannot widen it.
    """
    cutoff_text = _utc(cutoff)
    cutoff_utc = datetime.fromisoformat(cutoff_text)
    day = cutoff_utc.astimezone(_CHICAGO).date()
    key = _key(namespace, day)
    existing = read_snapshot(namespace, day)
    if existing is not None:
        return existing

    revisions = []
    for revision, collected_at in sorted(observations.items()):
        if datetime.fromisoformat(_utc(collected_at)) > cutoff_utc:
            continue
        record = read_revision(namespace, revision)
        if (
            cutoff_utc - _LOOKBACK
            <= datetime.fromisoformat(str(record["published_at"]))
            <= cutoff_utc
        ):
            read_revision(namespace, revision, retain=True)
            revisions.append(revision)

    inputs = {
        "cutoff": cutoff_text,
        "revisions": revisions,
        "coverage": dict(coverage),
        "policy_version": policy_version,
    }
    snapshot = {
        "day": day.isoformat(),
        "id": _hash(json.dumps(inputs, sort_keys=True)),
        "inputs": inputs,
    }
    if kv_set_if_absent(key, snapshot, _SNAPSHOT_TTL):
        return snapshot
    winner = read_snapshot(namespace, day)
    if winner is None:
        raise RuntimeError("Concurrent daily snapshot missing")
    return winner


def freeze_from_collection_runs(
    namespace: str,
    cutoff: datetime,
    manifests: Iterable[dict],
    *,
    expected_sources: Iterable[str],
    policy_version: str,
) -> dict:
    """Freeze stored collection observations and source coverage as of cutoff.

    Repeated reports of a revision keep the earliest confirmed observation.
    Coverage reflects the latest run started by cutoff for each expected
    source. The runner can rewrite a failed observation after a successful
    retry, so a result observed too late counts as pending for this snapshot.
    """
    cutoff = datetime.fromisoformat(_utc(cutoff))
    existing = read_snapshot(namespace, cutoff.astimezone(_CHICAGO).date())
    if existing is not None:
        return existing

    coverage = dict.fromkeys(expected_sources, "pending")
    if not coverage:
        raise ValueError("Snapshot intake requires expected sources")
    latest_runs: dict[str, tuple[datetime, str]] = {}
    observations: dict[str, datetime] = {}
    for manifest in manifests:
        started_at = datetime.fromisoformat(
            _utc(datetime.fromisoformat(manifest["run"]["started_at"]))
        )
        if started_at > cutoff:
            continue
        for source in manifest["run"]["sources"]:
            if source not in coverage:
                continue
            result = manifest["observations"].get(source)
            status = "pending"
            if result is not None:
                observed_at = datetime.fromisoformat(result["observed_at"])
                if observed_at.utcoffset() is None or observed_at < started_at:
                    raise ValueError("Invalid collection observation time")
                if observed_at <= cutoff:
                    status = result["status"]
                    # Degraded sources contribute what was read. Their coverage
                    # stays incomplete, so they cannot justify a quiet day.
                    if status in ("confirmed", "degraded"):
                        for revision in result["revision_ids"]:
                            observations[revision] = min(
                                observations.get(revision, observed_at), observed_at
                            )

            latest = latest_runs.get(source)
            if latest is None or started_at > latest[0]:
                latest_runs[source] = (started_at, status)
            elif started_at == latest[0]:
                # Multiple reports at the same start time only establish
                # coverage when they agree.
                latest_runs[source] = (
                    started_at,
                    status if status == latest[1] else "pending",
                )

    for source, (_, status) in latest_runs.items():
        coverage[source] = status
    return freeze_snapshot(namespace, cutoff, observations, coverage, policy_version)
