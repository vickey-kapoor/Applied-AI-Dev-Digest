"""Persist ownership and outcomes for a frozen daily digest snapshot."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from uuid import uuid4

from src.collection_store import _hash, _utc
from src.daily_snapshot import read_snapshot
from src.kv_client import kv_compare_and_set, kv_get_raw, kv_set_if_absent

_STATE_TTL = 14 * 24 * 60 * 60
_STATUS = {"processing", "ready", "skipped", "failed"}
Outcome = Literal["ready", "skipped", "failed"]


@dataclass(frozen=True)
class PreparationLease:
    """An exact claim on one version of a day's preparation state."""

    key: str
    expected_state: str
    expires_at: datetime
    revisions: tuple[str, ...]


def _key(namespace: str, day: date) -> str:
    return f"preparation:{_hash(namespace)}:{day.isoformat()}"


def _load(raw: str, day: date) -> dict:
    state = json.loads(raw)
    if (
        not isinstance(state, dict)
        or state.get("day") != day.isoformat()
        or state.get("status") not in _STATUS
        or type(state.get("version")) is not int
        or state["version"] < 1
        or type(state.get("attempts")) is not int
        or state["attempts"] < 1
    ):
        raise ValueError("Preparation state inconsistent")
    if state["status"] == "ready":
        payload = state.get("payload")
        if not isinstance(payload, str):
            raise ValueError("Invalid prepared payload type")
        if _hash(payload) != state.get("payload_sha256"):
            raise ValueError("Prepared payload hash mismatch")
    return state


def read_preparation(namespace: str, day: date) -> dict | None:
    """Read the current outcome. Reject a corrupt ready payload."""
    raw = kv_get_raw(_key(namespace, day))
    return None if raw is None else _load(raw, day)


def acquire_preparation(
    namespace: str,
    day: date,
    now: datetime,
    lease_for: timedelta,
) -> PreparationLease | None:
    """Acquire this day's frozen input or return None if another attempt owns it."""
    now = datetime.fromisoformat(_utc(now))
    if not timedelta(0) < lease_for < timedelta(seconds=_STATE_TTL):
        raise ValueError("Invalid preparation lease duration")

    key = _key(namespace, day)
    raw = kv_get_raw(key)
    current = _load(raw, day) if raw is not None else None
    if current is not None:
        status = current["status"]
        if status in {"ready", "skipped"}:
            return None
        if status == "processing" and now < datetime.fromisoformat(
            current["expires_at"]
        ):
            return None

    snapshot = read_snapshot(namespace, day)
    if snapshot is None:
        raise ValueError("Daily snapshot missing")
    if current is not None and current["snapshot_id"] != snapshot["id"]:
        raise ValueError("Preparation snapshot changed")

    expires_at = now + lease_for
    state = {
        "day": day.isoformat(),
        "snapshot_id": snapshot["id"],
        "status": "processing",
        "version": 1 if current is None else current["version"] + 1,
        "attempts": 1 if current is None else current["attempts"] + 1,
        "owner": uuid4().hex,
        "started_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    if raw is None:
        acquired = kv_set_if_absent(key, state, _STATE_TTL)
    else:
        acquired = kv_compare_and_set(key, raw, state, _STATE_TTL)
    if not acquired:
        return None
    return PreparationLease(
        key, json.dumps(state), expires_at, tuple(snapshot["inputs"]["revisions"])
    )


def _finish(
    lease: PreparationLease, now: datetime, status: Outcome, **details: object
) -> bool:
    finished_at = _utc(now)
    if datetime.fromisoformat(finished_at) >= lease.expires_at:
        return False
    current = json.loads(lease.expected_state)
    outcome = {
        "day": current["day"],
        "snapshot_id": current["snapshot_id"],
        "status": status,
        "version": current["version"] + 1,
        "attempts": current["attempts"],
        "started_at": current["started_at"],
        "finished_at": finished_at,
        **details,
    }
    return kv_compare_and_set(lease.key, lease.expected_state, outcome, _STATE_TTL)


def publish_ready(
    lease: PreparationLease,
    now: datetime,
    *,
    verified_payload: str,
    evidence_revision: str,
    verifier_version: str,
    editorial: dict | None = None,
    usage: dict | None = None,
    code_commit: str | None = None,
) -> bool:
    """Atomically record the verifier's exact rendered payload and ready status."""
    if not verified_payload.strip() or not verifier_version.strip():
        raise ValueError("Verified payload and verifier version are required")
    if evidence_revision not in lease.revisions:
        raise ValueError("Evidence revision is outside the frozen snapshot")
    return _finish(
        lease,
        now,
        "ready",
        payload=verified_payload,
        payload_sha256=_hash(verified_payload),
        evidence_revision=evidence_revision,
        verifier_version=verifier_version,
        **({"editorial": editorial} if editorial is not None else {}),
        **({"usage": usage} if usage is not None else {}),
        **({"code_commit": code_commit} if code_commit else {}),
    )


def record_skip(
    lease: PreparationLease,
    now: datetime,
    *,
    reason: str,
    editorial: dict | None = None,
    usage: dict | None = None,
) -> bool:
    """Record a completed quiet day with the caller's editorial reason."""
    if not reason.strip():
        raise ValueError("A skip reason is required")
    return _finish(
        lease,
        now,
        "skipped",
        reason=reason,
        **({"editorial": editorial} if editorial is not None else {}),
        **({"usage": usage} if usage is not None else {}),
    )


def record_failure(
    lease: PreparationLease,
    now: datetime,
    *,
    reason: str,
    usage: dict | None = None,
) -> bool:
    """Record an operational failure that can retry the same snapshot."""
    if not reason.strip():
        raise ValueError("A failure reason is required")
    return _finish(
        lease,
        now,
        "failed",
        reason=reason,
        **({"usage": usage} if usage is not None else {}),
    )
