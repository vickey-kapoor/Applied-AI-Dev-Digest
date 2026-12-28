"""Evaluate and run one leased recovery action through injected adapters."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from src.failure_notes import note
from src.recovery_decision import RecoveryAction, RecoveryState, decide_recovery
from src.recovery_lease import RecoveryLease

_SHADOW_NAMESPACE = "digest-shadow-v1"

_CHICAGO = ZoneInfo("America/Chicago")
_RETRY = {RecoveryAction.COLLECT, RecoveryAction.PREPARE}


class ClaimRecovery(Protocol):
    def __call__(
        self,
        namespace: str,
        day: date,
        state: RecoveryState,
        *,
        now: datetime,
        window_start: datetime,
        cutoff: datetime,
        lease_for: timedelta,
        retry_budget: int,
    ) -> RecoveryLease | None: ...


@dataclass(frozen=True)
class ShadowRecoveryAdapters:
    read_state: Callable[[str, date], RecoveryState]
    claim: ClaimRecovery
    release: Callable[[RecoveryLease], bool]
    collect: Callable[[str, date, RecoveryLease], bool]
    prepare: Callable[[str, date, RecoveryLease], bool]
    clock: Callable[[], datetime]
    # Return True once the missed day is durably recorded.
    mark_missed: Callable[[str, date], bool] | None = None


@dataclass(frozen=True)
class ShadowRecoveryReport:
    day: date
    action: RecoveryAction | None
    outcome: Literal[
        "observed",
        "missed",
        "not_acquired",
        "completed",
        "no_longer_eligible",
        "state_unavailable",
        "lease_failed",
        "retry_failed",
        "release_failed",
    ]


def run_shadow_recovery(
    namespace: str,
    *,
    window_start: datetime,
    cutoff: datetime,
    lease_for: timedelta,
    adapters: ShadowRecoveryAdapters,
    retry_budget: int = 1,
) -> ShadowRecoveryReport:
    """Run at most one collection or preparation retry via injected adapters.

    Each adapter must address the isolated shadow store. Terminal, archive and
    cutoff decisions are reported for other stages. This function has no
    delivery, archive writer or default operational adapter.
    """
    if namespace != _SHADOW_NAMESPACE and not re.fullmatch(
        r"shadow-[a-z0-9][a-z0-9-]{0,63}", namespace
    ):
        raise ValueError("An explicit shadow namespace is required")
    return run_recovery(
        namespace,
        window_start=window_start,
        cutoff=cutoff,
        lease_for=lease_for,
        adapters=adapters,
        retry_budget=retry_budget,
    )


def run_recovery(
    namespace: str,
    *,
    window_start: datetime,
    cutoff: datetime,
    lease_for: timedelta,
    adapters: ShadowRecoveryAdapters,
    retry_budget: int = 1,
) -> ShadowRecoveryReport:
    """Apply the same bounded retry to whichever namespace the caller owns."""
    now = adapters.clock()
    if now.utcoffset() is None:
        raise ValueError("Recovery clock must include a timezone")
    day = now.astimezone(_CHICAGO).date()

    try:
        state = adapters.read_state(namespace, day)
        action = decide_recovery(
            state,
            now=now,
            window_start=window_start,
            cutoff=cutoff,
            retry_budget=retry_budget,
        )
    except Exception as error:
        note(error)
        return ShadowRecoveryReport(day, None, "state_unavailable")
    if action == RecoveryAction.MARK_MISSED and adapters.mark_missed is not None:
        try:
            recorded = adapters.mark_missed(namespace, day) is True
        except Exception as error:
            note(error)
            return ShadowRecoveryReport(day, action, "state_unavailable")
        return ShadowRecoveryReport(day, action, "missed" if recorded else "observed")
    if action not in _RETRY:
        return ShadowRecoveryReport(day, action, "observed")
    try:
        lease = adapters.claim(
            namespace,
            day,
            state,
            now=now,
            window_start=window_start,
            cutoff=cutoff,
            lease_for=lease_for,
            retry_budget=retry_budget,
        )
    except Exception as error:
        note(error)
        return ShadowRecoveryReport(day, action, "lease_failed")
    if lease is None:
        return ShadowRecoveryReport(day, action, "not_acquired")

    outcome = _run_claimed(
        namespace, day, action, lease, window_start, cutoff, adapters
    )
    try:
        if adapters.release(lease) is not True:
            return ShadowRecoveryReport(day, action, "release_failed")
    except Exception as error:
        note(error)
        return ShadowRecoveryReport(day, action, "release_failed")
    return outcome


def _run_claimed(
    namespace: str,
    day: date,
    action: RecoveryAction,
    lease: RecoveryLease,
    window_start: datetime,
    cutoff: datetime,
    adapters: ShadowRecoveryAdapters,
) -> ShadowRecoveryReport:
    try:
        now = adapters.clock()
        current = adapters.read_state(namespace, day)
        # The lease already charged this attempt. Re-evaluate stage and time
        # eligibility without treating that charge as a second retry.
        eligibility = decide_recovery(
            replace(current, collection_retries=0, preparation_retries=0),
            now=now,
            window_start=window_start,
            cutoff=cutoff,
        )
        if (
            lease.action != action
            or now.astimezone(_CHICAGO).date() != day
            or now.timestamp() >= lease.expires_at.timestamp()
            or eligibility != action
        ):
            return ShadowRecoveryReport(day, action, "no_longer_eligible")
        worker = (
            adapters.collect if action == RecoveryAction.COLLECT else adapters.prepare
        )
        return ShadowRecoveryReport(
            day,
            action,
            "completed" if worker(namespace, day, lease) is True else "retry_failed",
        )
    except Exception as error:
        note(error)
        return ShadowRecoveryReport(day, action, "retry_failed")
