"""Collect sources and prepare one brief before the morning delivery window.

Nothing here can send. Only the preparation inside prepare and recover pays.
"""

from collections.abc import Mapping
from datetime import date, datetime, timedelta

from src.archive_recovery import remember_open_day
from src.collect_digest import collect_digest
from src.collection_runner import SourceAdapter
from src.digest_claim import can_send_today
from src.editorial_v2 import run_editorial_preparation
from src.morning_archive import keep_day_evidence, read_selection_history
from src.morning_runtime import (
    DELIVER_AT,
    PREPARE_AT,
    RECOVER_AT,
    Runtime,
    close_missed,
    instant,
    missed_report,
    settle_previous,
    settle_today,
    slots,
    today,
)
from src.preparation_state import read_preparation
from src.prepared_commit import current_commit
from src.recovery_decision import Delivery, Preparation, RecoveryAction, RecoveryState
from src.recovery_lease import RecoveryLease, claim_recovery, release_recovery
from src.shadow_recovery import ShadowRecoveryAdapters, run_recovery
from src.shadow_recovery_dispatch import _state

# One attempt makes at most two assessment and four drafting calls: two stories,
# each with one rewrite when its draft is too long. The lease also covers
# reading a full pool from Redis and the archive. Recovery's lease never passes its
# own cutoff.
MODEL_TIMEOUT_SECONDS = 180.0
PREPARE_LEASE = timedelta(minutes=25)
RECOVER_LEASE = timedelta(minutes=25)


def collect(runtime: Runtime) -> dict:
    """Run the most recent scheduled slot. A repeat only fills missing sources."""
    slot = slots(runtime.now())[-1]
    report = collect_digest(runtime.namespace, slot, adapters=runtime.sources())
    return {
        "status": report["status"],
        "slot": report["scheduled_at"],
        "sources": report["sources"],
    }


def _run_preparation(
    runtime: Runtime,
    cutoff: datetime,
    sources: Mapping[str, SourceAdapter],
    lease_for: timedelta,
) -> dict:
    day = today(cutoff)
    if runtime.keeps_records:
        remember_open_day(runtime.namespace, day)
    result = run_editorial_preparation(
        runtime.namespace,
        cutoff,
        client=runtime.model_client(),
        collection_slots=slots(cutoff),
        expected_sources=tuple(sources),
        clock=runtime.now,
        read_delivered_identities=lambda namespace: read_selection_history(
            namespace, day, runtime.archive, runtime.legacy_ledger
        ),
        lease_for=lease_for,
        require_budget=True,
        request_timeout=MODEL_TIMEOUT_SECONDS,
        code_commit=current_commit(),
    )
    if runtime.keeps_records and result.status in {"ready", "skipped"}:
        keep_day_evidence(runtime.namespace, day)
    return {"status": result.status, "reason": result.reason}


def prepare(runtime: Runtime) -> dict:
    """Freeze the 05:00 evidence and prepare one brief or a justified skip."""
    now = runtime.now()
    day = today(now)
    if not instant(day, PREPARE_AT) <= now < instant(day, RECOVER_AT):
        return {"status": "outside_window"}
    current = read_preparation(runtime.namespace, day)
    if current is not None and current["status"] in {"ready", "skipped"}:
        return {"status": "existing", "preparation": current["status"]}
    if not settle_previous(runtime):
        return {"status": "failed", "reason": "archive_unsettled"}
    # Never pay for a brief that today's claim already prevents from sending.
    if not can_send_today(retry_unsent=True):
        return {"status": "held"}
    return _run_preparation(
        runtime, instant(day, PREPARE_AT), runtime.sources(), PREPARE_LEASE
    )


def recover(runtime: Runtime) -> dict:
    """Retry a missing or failed preparation once, from the same evidence."""
    day = today(runtime.now())
    cutoff = instant(day, PREPARE_AT)
    if not settle_previous(runtime):
        return {"status": "failed", "reason": "archive_unsettled"}
    sources = runtime.sources()

    def read_state(namespace: str, current_day: date) -> RecoveryState:
        return _state(
            namespace,
            current_day,
            delivery=Delivery.PENDING
            if can_send_today(retry_unsent=True)
            else Delivery.CLAIMED,
            slot=slots(cutoff)[-1],
            prepare_cutoff=cutoff,
            sources=sources,
            now=runtime.now(),
        )

    def retry(_: str, __: date, lease: RecoveryLease) -> bool:
        remaining = lease.expires_at - runtime.now()
        return remaining > timedelta(0) and _run_preparation(
            runtime, cutoff, sources, remaining
        )["status"] in {"ready", "skipped"}

    report = run_recovery(
        runtime.namespace,
        window_start=instant(day, RECOVER_AT),
        cutoff=instant(day, DELIVER_AT),
        lease_for=RECOVER_LEASE,
        adapters=ShadowRecoveryAdapters(
            read_state=read_state,
            claim=claim_recovery,
            release=release_recovery,
            # Evidence fetched after 05:00 cannot join today's snapshot.
            collect=lambda *_: False,
            prepare=retry,
            clock=runtime.now,
            mark_missed=lambda _, missed: close_missed(runtime, missed) is not None,
        ),
    )
    status: str = report.outcome
    if status == "missed":
        return missed_report(runtime, day)
    if report.action is RecoveryAction.RECONCILE_ARCHIVE:
        settled = settle_today(runtime, day)
        return {
            "status": "archived" if settled else "archive_unsettled",
            "action": report.action,
        }
    if report.action is RecoveryAction.NONE or status in {
        "not_acquired",
        "no_longer_eligible",
    }:
        # A spent retry budget and a finished brief both leave nothing to run.
        prepared = read_state(runtime.namespace, day)
        status = (
            "no_action"
            if prepared.preparation in {Preparation.READY, Preparation.RUNNING}
            else "not_recovered"
        )
    result = {"status": status, "action": report.action}
    current = read_preparation(runtime.namespace, day)
    if current is not None and current["status"] == "failed":
        result["reason"] = current["reason"]
    return result
