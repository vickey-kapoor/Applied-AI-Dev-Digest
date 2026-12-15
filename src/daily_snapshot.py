"""Freeze the evidence available at a daily preparation cutoff."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src.collection_store import _hash, _utc, read_revision
from src.kv_client import kv_get_raw, kv_set_if_absent

_CHICAGO = ZoneInfo("America/Chicago")
_SNAPSHOT_TTL = 7 * 24 * 60 * 60
_LOOKBACK = timedelta(hours=72)


def _key(namespace: str, day: date) -> str:
    return f"collection:{_hash(namespace)}:snapshot:{day.isoformat()}"


def _load(key: str, day: date) -> dict | None:
    raw = kv_get_raw(key)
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
    snapshot = _load(_key(namespace, day), day)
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
