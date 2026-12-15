"""Decide which stage can recover from persisted state, without performing it."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class Preparation(StrEnum):
    MISSING = "missing"
    FAILED = "failed"
    RUNNING = "running"
    READY = "ready"


class Delivery(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"
    SENDING = "sending"
    DELIVERED = "delivered"
    AMBIGUOUS = "ambiguous_delivery"
    SKIPPED = "skipped"
    MISSED = "missed"


class RecoveryAction(StrEnum):
    NONE = "none"
    COLLECT = "collect"
    PREPARE = "prepare"
    RECONCILE_ARCHIVE = "reconcile_archive"
    HOLD = "hold"
    MARK_MISSED = "mark_missed"


@dataclass(frozen=True)
class RecoveryState:
    collection_complete: bool
    frozen_snapshot: bool
    preparation: Preparation = Preparation.MISSING
    delivery: Delivery = Delivery.PENDING
    archive_pending: bool = False
    collection_retries: int = 0
    preparation_retries: int = 0
    collection_retry_allowed: bool = True


def decide_recovery(
    state: RecoveryState,
    *,
    now: datetime,
    window_start: datetime,
    cutoff: datetime,
    retry_budget: int = 1,
) -> RecoveryAction:
    """Choose a bookkeeping or preparation action. Recovery never sends.

    Counts cover recovery attempts only. The caller must claim the action
    atomically before doing work and re-read state if the claim is contested.
    Missing or unreadable storage must fail before constructing this state.
    """
    if any(value.utcoffset() is None for value in (now, window_start, cutoff)):
        raise ValueError("Recovery times must include a timezone")
    # Subtraction and comparison of two datetimes with the same ZoneInfo may
    # disregard fold. Compare actual instants across DST transitions.
    now_at, start_at, cutoff_at = (
        value.timestamp() for value in (now, window_start, cutoff)
    )
    if start_at >= cutoff_at:
        raise ValueError("Recovery window must end after it starts")
    if min(retry_budget, state.collection_retries, state.preparation_retries) < 0:
        raise ValueError("Recovery retry counts cannot be negative")
    if not isinstance(state.delivery, Delivery) or not isinstance(
        state.preparation, Preparation
    ):
        raise ValueError("Unknown recovery stage state")

    if state.archive_pending:
        return RecoveryAction.RECONCILE_ARCHIVE
    if state.delivery in {Delivery.CLAIMED, Delivery.SENDING, Delivery.AMBIGUOUS}:
        return RecoveryAction.HOLD
    if state.delivery != Delivery.PENDING:
        return RecoveryAction.NONE
    if (
        state.preparation in {Preparation.RUNNING, Preparation.READY}
        or now_at < start_at
    ):
        return RecoveryAction.NONE
    if now_at >= cutoff_at:
        return RecoveryAction.MARK_MISSED
    if (
        state.collection_retry_allowed
        and not state.frozen_snapshot
        and not state.collection_complete
    ):
        if state.collection_retries < retry_budget:
            return RecoveryAction.COLLECT
        return RecoveryAction.NONE
    if state.preparation_retries < retry_budget:
        return RecoveryAction.PREPARE
    return RecoveryAction.NONE
