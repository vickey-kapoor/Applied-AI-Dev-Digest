"""Idempotently reconcile delivery audit events into a GitHub history file."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal, get_args

EventType = Literal[
    "claimed",
    "delivered",
    "ambiguous_delivery",
    "proven_non_delivery",
    "reconciled_delivered",
    "reconciled_non_delivery",
]


@dataclass(frozen=True)
class DeliveryAuditEvent:
    # An opaque UUID hex string, distinct from the Redis claim owner.
    day: date
    attempt_id: str
    event_type: EventType
    occurred_at: datetime
    payload_sha256: str | None = None
    canonical_event_id: str | None = None

    def _record(self) -> dict[str, str]:
        if (
            type(self.day) is not date
            or not re.fullmatch(r"[0-9a-f]{32}", self.attempt_id)
            or self.event_type not in get_args(EventType)
            or self.occurred_at.utcoffset() is None
        ):
            raise ValueError("Invalid delivery audit event")
        day = self.day.isoformat()
        identity = json.dumps([day, self.attempt_id, self.event_type])
        record = {
            "event_id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
            "day": day,
            "attempt_id": self.attempt_id,
            "event_type": self.event_type,
            "occurred_at": self.occurred_at.astimezone(timezone.utc).isoformat(),
        }
        if self.payload_sha256 is not None or self.canonical_event_id is not None:
            if (
                not isinstance(self.payload_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", self.payload_sha256)
                or not isinstance(self.canonical_event_id, str)
                or not self.canonical_event_id
                or self.canonical_event_id != self.canonical_event_id.strip()
            ):
                raise ValueError("Invalid delivery intent audit metadata")
            record["payload_sha256"] = self.payload_sha256
            record["canonical_event_id"] = self.canonical_event_id
        return record


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate delivery audit JSON key")
    return record


def _read_record(line: str) -> dict[str, str]:
    """Validate stored identity and normalize equivalent UTC timestamps."""
    try:
        record = json.loads(line, object_pairs_hook=_unique_keys)
        timestamp = datetime.fromisoformat(record["occurred_at"])
        if timestamp.utcoffset() != timedelta(0):
            raise ValueError("Archived timestamp must be UTC")
        expected = DeliveryAuditEvent(
            date.fromisoformat(record["day"]),
            record["attempt_id"],
            record["event_type"],
            timestamp,
            record.get("payload_sha256"),
            record.get("canonical_event_id"),
        )._record()
        record["occurred_at"] = expected["occurred_at"]
        if record != expected:
            raise ValueError("Archived event has unexpected fields or identity")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid archived delivery audit record") from error
    return expected


def reconcile_delivery_audit(history: str, pending: list[DeliveryAuditEvent]) -> str:
    """Append missing events to current history, without changing existing lines.

    Reapply the same pending events to the latest history after any Git write
    conflict. If an identity exists with different content or the history is
    unreadable, raise rather than overwrite evidence.
    """
    records: dict[str, dict[str, str]] = {}
    for line in history.splitlines():
        record = _read_record(line)
        event_id = record["event_id"]
        if event_id in records:
            raise ValueError("Duplicate archived delivery audit identity")
        records[event_id] = record

    append = []
    for event in pending:
        record = event._record()
        event_id = record["event_id"]
        existing = records.get(event_id)
        if existing is None:
            records[event_id] = record
            append.append(json.dumps(record, sort_keys=True))
        elif existing != record:
            raise ValueError("Conflicting delivery audit event")

    if not append:
        return history
    separator = "\n" if history and not history.endswith("\n") else ""
    return history + separator + "\n".join(append) + "\n"
