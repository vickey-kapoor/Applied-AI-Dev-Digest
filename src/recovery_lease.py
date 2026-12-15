"""Own a recovery attempt and count it atomically in the daily Redis ledger."""

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.kv_client import kv_compare_and_set, kv_get_raw, kv_set_if_absent
from src.recovery_decision import RecoveryAction, RecoveryState, decide_recovery

_TTL_SECONDS = 14 * 24 * 60 * 60
_CHICAGO = ZoneInfo("America/Chicago")
_COUNT_FIELDS = {
    RecoveryAction.COLLECT: "collection_retries",
    RecoveryAction.PREPARE: "preparation_retries",
}


@dataclass(frozen=True)
class RecoveryLease:
    key: str
    expected_record: str
    action: RecoveryAction
    expires_at: datetime


def _key(namespace: str, day: date) -> str:
    digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()
    return f"recovery:{digest}:{day.isoformat()}"


def _load(raw: str | None, day: date) -> dict:
    if raw is None:
        return {
            "day": day.isoformat(),
            "collection_retries": 0,
            "preparation_retries": 0,
            "lease": None,
        }
    record = json.loads(raw)
    if (
        not isinstance(record, dict)
        or record.get("day") != day.isoformat()
        or any(
            type(record.get(field)) is not int or record[field] < 0
            for field in _COUNT_FIELDS.values()
        )
        or "lease" not in record
    ):
        raise ValueError("Invalid recovery ledger")
    return record


def claim_recovery(
    namespace: str,
    day: date,
    state: RecoveryState,
    *,
    now: datetime,
    window_start: datetime,
    cutoff: datetime,
    lease_for: timedelta,
    retry_budget: int = 1,
) -> RecoveryLease | None:
    """Claim one collection or preparation retry and spend its budget at once.

    Recovery counts come from the Redis ledger. A retry consumes its budget
    even if the runner crashes. Recheck stage state before working, and rely
    on each stage's own guards when committing results. This lease never
    updates the preparation record, archive, or delivery claim.
    """
    if now.utcoffset() is None:
        raise ValueError("Recovery lease time must include a timezone")
    if now.astimezone(_CHICAGO).date() != day:
        raise ValueError("Recovery lease is for a different Chicago day")
    if not timedelta(0) < lease_for < timedelta(seconds=_TTL_SECONDS):
        raise ValueError("Invalid recovery lease duration")
    now = now.astimezone(timezone.utc)
    key = _key(namespace, day)
    raw = kv_get_raw(key)
    ledger = _load(raw, day)
    action = decide_recovery(
        replace(
            state,
            collection_retries=ledger["collection_retries"],
            preparation_retries=ledger["preparation_retries"],
        ),
        now=now,
        window_start=window_start,
        cutoff=cutoff,
        retry_budget=retry_budget,
    )
    if action not in _COUNT_FIELDS:
        return None

    current = ledger["lease"]
    if current is not None:
        expires = datetime.fromisoformat(current["expires_at"])
        if expires.utcoffset() is None:
            raise ValueError("Recovery lease expiry must include a timezone")
        if (
            not isinstance(current.get("owner"), str)
            or not current["owner"]
            or current.get("action") not in _COUNT_FIELDS
        ):
            raise ValueError("Invalid recovery lease ownership")
        if now < expires:
            return None

    expires_at = min(now + lease_for, cutoff.astimezone(timezone.utc))
    ledger[_COUNT_FIELDS[action]] += 1
    ledger["lease"] = {
        "owner": uuid4().hex,
        "action": action.value,
        "expires_at": expires_at.isoformat(),
    }
    if raw is None:
        acquired = kv_set_if_absent(key, ledger, _TTL_SECONDS)
    else:
        acquired = kv_compare_and_set(key, raw, ledger, _TTL_SECONDS)
    if not acquired:
        return None
    return RecoveryLease(key, json.dumps(ledger), action, expires_at)


def release_recovery(lease: RecoveryLease) -> bool:
    """Release the exact lease without refunding the consumed attempt."""
    ledger = json.loads(lease.expected_record)
    ledger["lease"] = None
    return kv_compare_and_set(lease.key, lease.expected_record, ledger, _TTL_SECONDS)
