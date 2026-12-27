"""Redis bookkeeping for delivery audit events awaiting a confirmed Git write."""

import hashlib
import json
import re
from datetime import date, datetime
from typing import TypedDict, cast

from src.delivery_audit import DeliveryAuditEvent, EventType, _read_record, _unique_keys
from src.kv_client import kv_eval, kv_get_raw, kv_set_if_absent

CONFIRMED_TTL_SECONDS = 14 * 24 * 60 * 60

# Plain SET removes any old TTL when new unresolved work is enqueued.
_REPLACE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
if ARGV[3] == '0' then
  redis.call('SET', KEYS[1], ARGV[2])
else
  redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
end
return 1
"""


class _Entry(TypedDict):
    event: dict[str, str]
    commit: str | None


def _key(namespace: str, day: date) -> str:
    digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()
    return f"archive:reconcile:{digest}:{day.isoformat()}"


def _commit_sha(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}", value))


def _load(raw: str | None, day: date) -> dict[str, _Entry]:
    if raw is None:
        return {}
    entries = json.loads(raw, object_pairs_hook=_unique_keys)
    if not isinstance(entries, dict) or not entries:
        raise ValueError("Invalid archive reconciliation record")
    for event_id, entry in entries.items():
        if not isinstance(entry, dict) or entry.keys() != {"event", "commit"}:
            raise ValueError("Invalid archive reconciliation entry")
        event = _read_record(json.dumps(entry["event"]))
        if (
            event["event_id"] != event_id
            or event["day"] != day.isoformat()
            or (entry["commit"] is not None and not _commit_sha(entry["commit"]))
        ):
            raise ValueError("Invalid archive reconciliation entry")
        entry["event"] = event
    return entries


def _save(key: str, expected: str | None, entries: dict[str, _Entry]) -> bool:
    if expected is None:
        return kv_set_if_absent(key, entries)
    ttl = (
        0
        if any(entry["commit"] is None for entry in entries.values())
        else CONFIRMED_TTL_SECONDS
    )
    reply = kv_eval(_REPLACE, [key], [expected, json.dumps(entries), str(ttl)])
    if type(reply) is not int or reply not in (0, 1):
        raise ValueError("Invalid Redis archive write acknowledgement")
    return reply == 1


def _entry(entries: dict[str, _Entry], event: dict[str, str]) -> _Entry | None:
    existing = entries.get(event["event_id"])
    if existing is not None and existing["event"] != event:
        raise ValueError("Conflicting archive reconciliation event")
    return existing


def enqueue_archive_event(namespace: str, event: DeliveryAuditEvent) -> None:
    """Record one event until a Git write is confirmed. Identical replay is safe."""
    record = event._record()
    key = _key(namespace, event.day)
    for _ in range(4):
        raw = kv_get_raw(key)
        entries = _load(raw, event.day)
        if _entry(entries, record) is not None:
            return
        entries[record["event_id"]] = {"event": record, "commit": None}
        if _save(key, raw, entries):
            return
    raise RuntimeError("Archive reconciliation changed concurrently")


def pending_archive_events(namespace: str, day: date) -> list[DeliveryAuditEvent]:
    return _events(namespace, day, include_confirmed=False)


def recorded_archive_events(namespace: str, day: date) -> list[DeliveryAuditEvent]:
    """Return every queued event of the day, whether or not Git confirmed it."""
    return _events(namespace, day, include_confirmed=True)


def _events(
    namespace: str, day: date, *, include_confirmed: bool
) -> list[DeliveryAuditEvent]:
    entries = _load(kv_get_raw(_key(namespace, day)), day)
    events = []
    for entry in entries.values():
        if include_confirmed or entry["commit"] is None:
            record = entry["event"]
            events.append(
                DeliveryAuditEvent(
                    day,
                    record["attempt_id"],
                    cast(EventType, record["event_type"]),
                    datetime.fromisoformat(record["occurred_at"]),
                    record.get("payload_sha256"),
                    record.get("canonical_event_id"),
                )
            )
    return events


def confirm_archived_event(
    namespace: str, event: DeliveryAuditEvent, confirmed_commit: str
) -> bool:
    """Confirm the exact queued event after the writer verifies the Git commit.

    The caller supplies a commit known to contain the event, never a local
    unpushed commit. Once confirmed, replay keeps the original commit receipt.
    """
    if not _commit_sha(confirmed_commit):
        raise ValueError("Expected confirmed Git commit SHA")
    record = event._record()
    key = _key(namespace, event.day)
    for _ in range(4):
        raw = kv_get_raw(key)
        entries = _load(raw, event.day)
        existing = _entry(entries, record)
        if existing is None:
            return False
        if existing["commit"] is not None:
            return True
        existing["commit"] = confirmed_commit
        if _save(key, raw, entries):
            return True
    raise RuntimeError("Archive reconciliation changed concurrently")
