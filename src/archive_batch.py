"""Durable, namespace-scoped replay of a daily archive bundle without sending."""

import json
from datetime import date, datetime
from hashlib import sha256
from typing import cast

from src.delivery_audit import DeliveryAuditEvent, EventType, _read_record, _unique_keys
from src.digest_archive import _dump, validate_day
from src.git_digest_archive import DigestArchive
from src.kv_client import kv_compare_and_set, kv_get_raw, kv_set_if_absent
from src.pending_archive import CONFIRMED_TTL_SECONDS, _commit_sha


def _key(namespace: str, day: date) -> str:
    if not namespace.strip() or type(day) is not date:
        raise ValueError("Expected an archive namespace and day")
    return f"archive:reconcile:batch:{sha256(namespace.encode()).hexdigest()}:{day.isoformat()}"


def _load(raw: str, key: str) -> dict:
    obj = json.loads(raw, object_pairs_hook=_unique_keys)
    if (
        not isinstance(obj, dict)
        or set(obj) != {"key", "digest", "batch", "commit"}
        or obj["key"] != key
        or sha256(_dump(obj["batch"])).hexdigest() != obj["digest"]
        or (obj["commit"] is not None and not _commit_sha(obj["commit"]))
    ):
        raise ValueError("Invalid archive receipt")
    return obj


def enqueue_day(
    namespace: str,
    day: date,
    *,
    entry: dict,
    candidates: list[dict],
    detail: dict | None = None,
    events: tuple[DeliveryAuditEvent, ...] = (),
) -> None:
    """Validate before staging. Unconfirmed records have no expiration."""
    key = _key(namespace, day)
    if entry["date"] != day.isoformat():
        raise ValueError("Wrong archive day")
    batch: dict = dict(
        entry=entry, candidates=sorted(candidates, key=lambda x: x["id"]), detail=detail
    )
    validate_day(b"", **batch, events=events)
    batch["events"] = [e._record() for e in events]
    digest = sha256(_dump(batch)).hexdigest()
    if not kv_set_if_absent(
        key, dict(key=key, digest=digest, batch=batch, commit=None)
    ):
        existing = kv_get_raw(key)
        if not existing or _load(existing, key)["digest"] != digest:
            raise ValueError("Different or missing archive batch")


def replay_day(namespace: str, day: date, archive: DigestArchive) -> str | None:
    key = _key(namespace, day)
    raw = kv_get_raw(key)
    if raw is None:
        return None
    record = _load(raw, key)
    batch = record["batch"]
    if batch["entry"]["date"] != day.isoformat():
        raise ValueError("Mismatched day in archive batch")
    if record["commit"] is not None:
        return record["commit"]
    commit = _publish(batch, archive)
    record["commit"] = commit
    if not kv_compare_and_set(key, raw, record, CONFIRMED_TTL_SECONDS):
        raise RuntimeError("Receipt changed during archive publication")
    return commit


def republish_day(namespace: str, day: date, archive: DigestArchive) -> None:
    """Write a confirmed day again after the branch lost it. Keep its receipt."""
    key = _key(namespace, day)
    raw = kv_get_raw(key)
    if raw is None:
        return
    record = _load(raw, key)
    if record["batch"]["entry"]["date"] != day.isoformat():
        raise ValueError("Mismatched day in archive batch")
    if record["commit"] is not None:
        _publish(record["batch"], archive)


def _publish(batch: dict, archive: DigestArchive) -> str:
    events = []
    for item in batch["events"]:
        row = _read_record(json.dumps(item))
        events.append(
            DeliveryAuditEvent(
                day=date.fromisoformat(row["day"]),
                attempt_id=row["attempt_id"],
                event_type=cast(EventType, row["event_type"]),
                occurred_at=datetime.fromisoformat(row["occurred_at"]),
                payload_sha256=row.get("payload_sha256"),
                canonical_event_id=row.get("canonical_event_id"),
            )
        )
    commit = archive.record_day(**{**batch, "events": tuple(events)})
    if not _commit_sha(commit):
        raise ValueError("Missing archive commit")
    return commit
