"""Run one recovery action in explicitly enabled, isolated shadow state."""

import argparse
import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from src.collect_digest import collect_digest, collection_run_id
from src.collection_runner import SourceAdapter, read_run
from src.collection_schedule import expected_collection_slots
from src.daily_snapshot import _CHICAGO, _LOOKBACK, read_snapshot
from src.delivery_intent import TerminalOutcome, read_delivery_intent
from src.fetchers.blog_adapter import curated_blog_adapters
from src.openai_call import unique_fields
from src.pending_archive import pending_archive_events
from src.preparation_stage import run_preparation
from src.preparation_state import read_preparation
from src.recovery_decision import Delivery, Preparation, RecoveryState
from src.recovery_lease import RecoveryLease, claim_recovery, release_recovery
from src.shadow_collection import SHADOW_COLLECTION_TIMES, SHADOW_NAMESPACE
from src.shadow_preparation import (
    _VERSION,
    _RecordedResponses,
    _read_json,
    _shadow_redis,
)
from src.shadow_recovery import ShadowRecoveryAdapters, run_shadow_recovery

_LEASE_FOR = timedelta(minutes=5)
_TERMINAL = {
    TerminalOutcome.DELIVERED: Delivery.DELIVERED,
    TerminalOutcome.AMBIGUOUS: Delivery.AMBIGUOUS,
    TerminalOutcome.PROVEN_NON_DELIVERY: Delivery.MISSED,
}
_HISTORY_STATES = {
    Delivery.PENDING,
    Delivery.DELIVERED,
    Delivery.AMBIGUOUS,
    Delivery.SKIPPED,
    Delivery.MISSED,
}


def _history(
    path: Path, expected_sha256: str, day: date
) -> tuple[Delivery, frozenset[str]]:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Shadow history hash mismatch")
    return parse_history(raw, day)


def parse_history(raw: bytes, day: date) -> tuple[Delivery, frozenset[str]]:
    record = json.loads(raw, object_pairs_hook=unique_fields)
    if (
        not isinstance(record, dict)
        or record.keys() != {"namespace", "day", "delivery", "delivered_identities"}
        or record["namespace"] != SHADOW_NAMESPACE
        or record["day"] != day.isoformat()
    ):
        raise ValueError("Shadow history scope mismatch")
    delivery = Delivery(record["delivery"])
    identities = record["delivered_identities"]
    if (
        delivery not in _HISTORY_STATES
        or not isinstance(identities, list)
        or any(
            not isinstance(item, str) or not item or item.strip() != item
            for item in identities
        )
    ):
        raise ValueError("Incomplete verified shadow history")
    return delivery, frozenset(identities)


def _preparation(namespace: str, day: date, now: datetime) -> tuple[Preparation, bool]:
    record = read_preparation(namespace, day)
    if record is None:
        return Preparation.MISSING, False
    match record["status"]:
        case "ready":
            return Preparation.READY, False
        case "skipped":
            return Preparation.READY, True
        case "failed":
            return Preparation.FAILED, False
        case "processing":
            expiry = datetime.fromisoformat(record["expires_at"])
            if expiry.utcoffset() is None:
                raise ValueError("Unknown shadow preparation expiry")
            return (Preparation.RUNNING if now < expiry else Preparation.FAILED), False
        case _:
            raise ValueError("Unknown shadow preparation state")


def _collection_confirmed(
    namespace: str,
    slot: datetime,
    cutoff: datetime,
    sources: Mapping[str, SourceAdapter],
) -> bool:
    record = read_run(namespace, collection_run_id(slot))
    if record is None:
        return False
    header = record["run"]
    if (
        datetime.fromisoformat(header["started_at"]) != slot
        or set(header["sources"]) != set(sources)
        or not set(record["observations"]) <= set(sources)
    ):
        raise ValueError("Invalid shadow collection run")
    for source in sources:
        row = record["observations"].get(source)
        if row is None or row["status"] != "confirmed":
            return False
        observed = datetime.fromisoformat(row["observed_at"])
        if observed.utcoffset() is None or observed < slot:
            raise ValueError("Invalid shadow collection observation")
        if observed > cutoff:
            return False
    return True


def _state(
    namespace: str,
    day: date,
    *,
    delivery: Delivery,
    slot: datetime,
    prepare_cutoff: datetime,
    sources: Mapping[str, SourceAdapter],
    now: datetime,
) -> RecoveryState:
    # Any evidence of possible transmission or pending archive work closes retries.
    intent = read_delivery_intent(namespace, day)
    pending = bool(pending_archive_events(namespace, day))
    if intent is not None:
        _, archived = intent
        delivery = (
            Delivery.AMBIGUOUS if archived is None else _TERMINAL[archived.outcome]
        )
    if pending or delivery != Delivery.PENDING:
        return RecoveryState(False, False, delivery=delivery, archive_pending=pending)
    preparation, skipped = _preparation(namespace, day, now)
    snapshot = read_snapshot(namespace, day)
    return RecoveryState(
        collection_complete=snapshot is not None
        or _collection_confirmed(namespace, slot, prepare_cutoff, sources),
        frozen_snapshot=snapshot is not None,
        preparation=preparation,
        delivery=Delivery.SKIPPED if skipped else delivery,
        # Evidence observed after the selection cutoff cannot repair today's
        # collection. Preparation may still use verified pre-cutoff evidence.
        collection_retry_allowed=now < prepare_cutoff,
    )


def _chicago_time(value: datetime) -> datetime:
    offset = value.utcoffset()
    local = value.astimezone(_CHICAGO) if offset is not None else None
    if local is None or offset != local.utcoffset():
        raise ValueError("Recovery inputs must use Chicago's local UTC offset")
    return local.astimezone(timezone.utc)


def run_shadow_recovery_dispatch(
    *,
    prepare_cutoff: datetime,
    window_start: datetime,
    delivery_cutoff: datetime,
    fixture_file: Path,
    history_file: Path,
    history_sha256: str,
    clock: Callable[[], datetime],
    sources: Mapping[str, SourceAdapter] | None = None,
) -> dict:
    prepare_cutoff = _chicago_time(prepare_cutoff)
    window_start = _chicago_time(window_start)
    delivery_cutoff = _chicago_time(delivery_cutoff)
    day = prepare_cutoff.astimezone(_CHICAGO).date()
    if (
        not window_start < delivery_cutoff
        or not prepare_cutoff < delivery_cutoff
        or any(
            value.astimezone(_CHICAGO).date() != day
            for value in (window_start, delivery_cutoff)
        )
    ):
        raise ValueError(
            "Recovery cutoffs must share one Chicago date and precede delivery cutoff"
        )
    now = clock()
    if now.utcoffset() is None or now.astimezone(_CHICAGO).date() != day:
        raise ValueError("Recovery run does not match the Chicago date")
    delivery, delivered_identities = _history(history_file, history_sha256, day)
    _read_json(fixture_file)
    responses = _RecordedResponses(fixture_file)
    adapters = curated_blog_adapters() if sources is None else sources
    if not adapters:
        raise ValueError("Missing shadow collection adapters")
    slots = expected_collection_slots(
        prepare_cutoff - _LOOKBACK, prepare_cutoff, SHADOW_COLLECTION_TIMES
    )

    def read_state(namespace: str, current_day: date) -> RecoveryState:
        return _state(
            namespace,
            current_day,
            delivery=delivery,
            slot=slots[-1],
            prepare_cutoff=prepare_cutoff,
            sources=adapters,
            now=clock(),
        )

    def collect(namespace: str, _: date, lease: RecoveryLease) -> bool:
        current = clock()
        if not slots[-1] <= current < min(prepare_cutoff, lease.expires_at):
            return False
        return (
            collect_digest(namespace, slots[-1], adapters=adapters)["status"]
            == "confirmed"
        )

    def prepare(namespace: str, _: date, lease: RecoveryLease) -> bool:
        current = clock()
        if not prepare_cutoff <= current < lease.expires_at:
            return False
        result = run_preparation(
            namespace,
            prepare_cutoff,
            collection_slots=slots,
            expected_sources=adapters.keys(),
            policy_version=_VERSION,
            verifier_version=_VERSION,
            lease_for=lease.expires_at - current,
            clock=clock,
            assess=responses.assess,
            draft=responses.draft,
            read_delivered_identities=lambda _: delivered_identities,
        )
        return result.status in {"ready", "skipped"}

    # Before preparation opens, only a collection retry can do useful work.
    def claim(
        namespace: str,
        day: date,
        state: RecoveryState,
        *,
        now: datetime,
        window_start: datetime,
        cutoff: datetime,
        lease_for: timedelta,
        retry_budget: int,
    ) -> RecoveryLease | None:
        if now < prepare_cutoff and (
            state.collection_complete or state.frozen_snapshot or now < slots[-1]
        ):
            return None
        return claim_recovery(
            namespace,
            day,
            state,
            now=now,
            window_start=window_start,
            cutoff=cutoff,
            lease_for=lease_for,
            retry_budget=retry_budget,
        )

    with _shadow_redis():
        report = run_shadow_recovery(
            SHADOW_NAMESPACE,
            window_start=window_start,
            cutoff=delivery_cutoff,
            lease_for=_LEASE_FOR,
            adapters=ShadowRecoveryAdapters(
                read_state, claim, release_recovery, collect, prepare, clock
            ),
        )
    return {
        **asdict(report),
        "day": report.day.isoformat(),
        "mock_assessment_calls": responses.assessment_calls,
        "mock_draft_calls": responses.draft_calls,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-cutoff", required=True)
    parser.add_argument("--window-start", required=True)
    parser.add_argument("--delivery-cutoff", required=True)
    parser.add_argument("--fixtures", required=True, type=Path)
    parser.add_argument("--history", required=True, type=Path)
    parser.add_argument("--history-sha256", required=True)
    args = parser.parse_args()
    if os.environ.get("SHADOW_RECOVERY_ENABLED") != "true":
        print(json.dumps({"outcome": "disabled"}))
        return 0
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = run_shadow_recovery_dispatch(
            prepare_cutoff=datetime.fromisoformat(args.prepare_cutoff),
            window_start=datetime.fromisoformat(args.window_start),
            delivery_cutoff=datetime.fromisoformat(args.delivery_cutoff),
            fixture_file=args.fixtures,
            history_file=args.history,
            history_sha256=args.history_sha256,
            clock=lambda: datetime.now(timezone.utc),
        )
    except Exception:
        report = {"outcome": "recovery_unavailable"}
    finally:
        logging.disable(previous)
    print(json.dumps(report, sort_keys=True))
    return (
        0
        if report["outcome"]
        in {"observed", "not_acquired", "no_longer_eligible", "completed"}
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
