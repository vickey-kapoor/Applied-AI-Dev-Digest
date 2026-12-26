"""Production morning path: collect, prepare, recover, deliver and archive.

Disabled unless DIGEST_ACTIVE_SENDER is exactly "morning". Only the archive stage
runs with any switch value, because it cannot send and a rollback still has to
finish earlier records. No workflow runs this module yet. Stage data has its own
namespace, while the daily claim is the same Redis record the current sender
uses, so both can never send on one day.

Only preparation can pay for model calls. It needs OPENAI_API_KEY and the approved
DIGEST_DAILY_MODEL_BUDGET_USD and DIGEST_MONTHLY_MODEL_BUDGET_USD. There are no
defaults: without both amounts nothing is spent and the stage reports
budget_refused. The recover stage can repeat a failed preparation, so it gets the
same key and amounts and shares the same spending record. No other stage does.

Change the source roster only between days. A repeated collection slot refuses a
source set that differs from the one it started with.
"""

import argparse
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import NoReturn

from openai import OpenAI

from src.collect_digest import collect_digest, collection_run_id
from src.collection_runner import SourceAdapter, read_run
from src.collection_schedule import expected_collection_slots
from src.daily_snapshot import _CHICAGO, _LOOKBACK
from src.delivery_intent import DeliveryIntent, read_delivery_intent
from src.delivery_preflight import DeliveryRefusal
from src.digest_claim import can_send_today
from src.editorial_scope import VERIFIER_VERSION
from src.editorial_v2 import run_editorial_preparation
from src.fenced_delivery import deliver_with_intent
from src.fetchers.expanded_registry import morning_adapters
from src.git_digest_archive import DigestArchive
from src.missed_day import close_if_missed, read_missed
from src.morning_archive import (
    LEGACY_LEDGER,
    Settlement,
    day_is_closed,
    read_selection_history,
    settle_day,
    settle_previous_days,
)
from src.preparation_state import read_preparation
from src.prepared_delivery import (
    DeliveryHistory,
    DeliveryResult,
    DeliveryStop,
    Outcome,
    Transport,
)
from src.recovery_decision import Delivery, Preparation, RecoveryAction, RecoveryState
from src.recovery_lease import RecoveryLease, claim_recovery, release_recovery
from src.shadow_recovery import ShadowRecoveryAdapters, run_recovery
from src.shadow_recovery_dispatch import _state
from src.telegram_sender import send_telegram_message

NAMESPACE = "digest-production-v1"
SWITCH = "DIGEST_ACTIVE_SENDER"
ACTIVE = "morning"
REPOSITORY = "vickey-kapoor/Applied-AI-Dev-Digest"

COLLECTION_TIMES = (*(time(hour) for hour in range(0, 24, 4)), time(4, 30))
PREPARE_AT = time(5)
RECOVER_AT = time(6, 30)
DELIVER_AT = time(7, 30)
DELIVERY_CLOSES = time(8)

_HEALTHY = {
    "confirmed",
    "ready",
    "skipped",
    "existing",
    "busy",
    "no_action",
    "completed",
    "delivered",
    "already_delivered",
    "archived",
}


@dataclass(frozen=True)
class Runtime:
    """Everything that touches the outside world. Factories run only on use."""

    clock: Callable[[], datetime]
    read_switch: Callable[[], str | None]
    trusted: bool
    run_id: str
    archive: DigestArchive
    legacy_ledger: Path
    sources: Callable[[], Mapping[str, SourceAdapter]]
    model_client: Callable[[], OpenAI]
    transport: Callable[[], Transport]

    def active(self) -> bool:
        """Any missing, unreadable or different value means this path is off."""
        try:
            return self.read_switch() == ACTIVE
        except Exception:
            return False

    def now(self) -> datetime:
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("The morning clock must include a timezone")
        return now.astimezone(timezone.utc)


def _instant(day: date, at: time) -> datetime:
    return datetime.combine(day, at, _CHICAGO).astimezone(timezone.utc)


def _today(now: datetime) -> date:
    return now.astimezone(_CHICAGO).date()


def _slots(cutoff: datetime) -> tuple[datetime, ...]:
    return expected_collection_slots(cutoff - _LOOKBACK, cutoff, COLLECTION_TIMES)


def _close_missed(
    runtime: Runtime, day: date, closed_elsewhere: Callable[[], bool] = lambda: False
) -> dict | None:
    return close_if_missed(
        NAMESPACE,
        day,
        runtime.now(),
        preparation_closed=_instant(day, DELIVER_AT),
        delivery_closed=_instant(day, DELIVERY_CLOSES),
        closed_elsewhere=closed_elsewhere,
    )


def _operated(day: date) -> bool:
    """Ignore days before this path collected evidence for that morning."""
    start, end = _instant(day, time(0)), _instant(day, PREPARE_AT)
    return read_preparation(NAMESPACE, day) is not None or any(
        read_run(NAMESPACE, collection_run_id(slot)) is not None
        for slot in expected_collection_slots(start, end, COLLECTION_TIMES)
    )


def _close_previous(runtime: Runtime, day: date) -> bool:
    """Record a day that no delivery run ever closed. True means newly closed."""
    if read_missed(NAMESPACE, day) is not None or not _operated(day):
        return False
    in_ledger = partial(day_is_closed, day, runtime.archive, runtime.legacy_ledger)
    return _close_missed(runtime, day, in_ledger) is not None


def _settle_previous(runtime: Runtime) -> bool:
    now = runtime.now()
    try:
        settle_previous_days(
            NAMESPACE,
            runtime.archive,
            today=_today(now),
            now=now,
            run_id=runtime.run_id,
            close_missed=partial(_close_previous, runtime),
        )
    except Exception:
        return False
    return True


def _settle_today(runtime: Runtime, day: date) -> bool:
    now = runtime.now()
    try:
        return (
            settle_day(
                NAMESPACE,
                day,
                runtime.archive,
                today=_today(now),
                now=now,
                run_id=runtime.run_id,
            )
            is not Settlement.UNRESOLVED
        )
    except Exception:
        return False


def collect(runtime: Runtime) -> dict:
    """Run the most recent scheduled slot. A repeat only fills missing sources."""
    slot = _slots(runtime.now())[-1]
    report = collect_digest(NAMESPACE, slot, adapters=runtime.sources())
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
    day = _today(cutoff)
    result = run_editorial_preparation(
        NAMESPACE,
        cutoff,
        client=runtime.model_client(),
        collection_slots=_slots(cutoff),
        expected_sources=tuple(sources),
        clock=runtime.now,
        read_delivered_identities=lambda namespace: read_selection_history(
            namespace, day, runtime.archive, runtime.legacy_ledger
        ),
        lease_for=lease_for,
        require_budget=True,
    )
    return {"status": result.status, "reason": result.reason}


def prepare(runtime: Runtime) -> dict:
    """Freeze the 05:00 evidence and prepare one brief or a justified skip."""
    now = runtime.now()
    day = _today(now)
    if not _instant(day, PREPARE_AT) <= now < _instant(day, RECOVER_AT):
        return {"status": "outside_window"}
    current = read_preparation(NAMESPACE, day)
    if current is not None and current["status"] in {"ready", "skipped"}:
        return {"status": "existing", "preparation": current["status"]}
    # Never pay for a brief that today's claim already prevents from sending.
    if not can_send_today():
        return {"status": "held"}
    if not _settle_previous(runtime):
        return {"status": "failed", "reason": "archive_unsettled"}
    return _run_preparation(
        runtime, _instant(day, PREPARE_AT), runtime.sources(), timedelta(minutes=10)
    )


def recover(runtime: Runtime) -> dict:
    """Retry a missing or failed preparation once, from the same evidence."""
    day = _today(runtime.now())
    cutoff = _instant(day, PREPARE_AT)
    if not _settle_previous(runtime):
        return {"status": "failed", "reason": "archive_unsettled"}
    sources = runtime.sources()

    def read_state(namespace: str, current_day: date) -> RecoveryState:
        return _state(
            namespace,
            current_day,
            delivery=Delivery.PENDING if can_send_today() else Delivery.CLAIMED,
            slot=_slots(cutoff)[-1],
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
        NAMESPACE,
        window_start=_instant(day, RECOVER_AT),
        cutoff=_instant(day, DELIVER_AT),
        lease_for=timedelta(minutes=5),
        adapters=ShadowRecoveryAdapters(
            read_state=read_state,
            claim=claim_recovery,
            release=release_recovery,
            # Evidence fetched after 05:00 cannot join today's snapshot.
            collect=lambda *_: False,
            prepare=retry,
            clock=runtime.now,
            mark_missed=lambda _, missed: _close_missed(runtime, missed) is not None,
        ),
    )
    status: str = report.outcome
    if status == "missed":
        return _missed_report(runtime, day)
    if report.action is RecoveryAction.RECONCILE_ARCHIVE:
        settled = _settle_today(runtime, day)
        return {
            "status": "archived" if settled else "archive_unsettled",
            "action": report.action,
        }
    if report.action is RecoveryAction.NONE or status in {
        "not_acquired",
        "no_longer_eligible",
    }:
        # A spent retry budget and a finished brief both leave nothing to run.
        prepared = read_state(NAMESPACE, day)
        status = (
            "no_action"
            if prepared.preparation in {Preparation.READY, Preparation.RUNNING}
            else "not_recovered"
        )
    result = {"status": status, "action": report.action}
    current = read_preparation(NAMESPACE, day)
    if current is not None and current["status"] == "failed":
        result["reason"] = current["reason"]
    return result


def _missed_report(runtime: Runtime, day: date) -> dict:
    missed = read_missed(NAMESPACE, day)
    if missed is None:
        raise RuntimeError("Missed delivery record disappeared")
    return {
        "status": "missed",
        "reason": missed["reason"],
        "archive_settled": _settle_today(runtime, day),
    }


def _history(
    runtime: Runtime, day: date, own: DeliveryIntent | None
) -> DeliveryHistory:
    if read_missed(NAMESPACE, day) is not None:
        return DeliveryHistory.TERMINAL
    if own is not None:
        # Both ledgers were read before the claim. The fence reader has just
        # confirmed that this attempt still owns the day.
        return DeliveryHistory.CLEAR
    return (
        DeliveryHistory.TERMINAL
        if day_is_closed(day, runtime.archive, runtime.legacy_ledger)
        else DeliveryHistory.CLEAR
    )


def _closed_status(day: date) -> str:
    fence = read_delivery_intent(NAMESPACE, day)
    if fence is None or fence[1] is None:
        return "held"
    return (
        "already_delivered"
        if fence[1].outcome.value == Outcome.DELIVERED.value
        else fence[1].outcome.value
    )


def _describe(
    day: date,
    result: DeliveryResult | DeliveryStop | DeliveryRefusal,
) -> str:
    if isinstance(result, DeliveryResult):
        return result.outcome.status.value
    prepared = read_preparation(NAMESPACE, day)
    if prepared is not None and prepared["status"] == "skipped":
        return "skipped"
    if result in {DeliveryStop.HISTORY_BLOCKED, DeliveryStop.CLAIM_HELD} or (
        result is DeliveryStop.OUTSIDE_WINDOW
        and read_delivery_intent(NAMESPACE, day) is not None
    ):
        return _closed_status(day)
    return result.value


def deliver(runtime: Runtime) -> dict:
    """Send today's exact prepared payload at most once, then archive the outcome."""
    day = _today(runtime.now())
    if not _settle_previous(runtime):
        return {"status": "archive_unsettled"}
    result = deliver_with_intent(
        NAMESPACE,
        trusted_invocation=runtime.trusted,
        verifier_version=VERIFIER_VERSION,
        opens_at=DELIVER_AT,
        closes_at=DELIVERY_CLOSES,
        clock=runtime.now,
        read_history=partial(_history, runtime),
        transport=lambda payload, **guard: runtime.transport()(payload, **guard),
        authorize=runtime.active,
    )
    if (
        not isinstance(result, DeliveryResult)
        and result is not DeliveryStop.SENDER_INACTIVE
        and _close_missed(runtime, day) is not None
    ):
        return _missed_report(runtime, day)
    settled = _settle_today(runtime, day)
    report = {"status": _describe(day, result), "archive_settled": settled}
    if isinstance(result, DeliveryResult):
        report["claim_update_confirmed"] = result.claim_update_confirmed
    return report


def archive(runtime: Runtime) -> dict:
    """Repair unfinished archive writes. This stage has no way to send."""
    settled = _settle_previous(runtime)
    settled = _settle_today(runtime, _today(runtime.now())) and settled
    return {"status": "archived" if settled else "archive_unsettled"}


STAGES: dict[str, Callable[[Runtime], dict]] = {
    "collect": collect,
    "prepare": prepare,
    "recover": recover,
    "deliver": deliver,
    "archive": archive,
}


_PAID_STAGES = {"prepare", "recover"}


def _not_for_repair() -> NoReturn:
    raise RuntimeError("Archive repair cannot fetch, call a model or send")


def _not_paid() -> NoReturn:
    raise RuntimeError("Only preparation can call a model")


def run(stage: str, runtime: Runtime) -> dict:
    """Refuse before any storage, network or model access unless switched on."""
    if stage == "archive":
        # Take away every factory that could send or spend, whatever the switch.
        runtime = replace(
            runtime,
            transport=_not_for_repair,
            model_client=_not_for_repair,
            sources=_not_for_repair,
        )
    elif not runtime.active():
        return {"stage": stage, "status": "sender_inactive"}
    elif stage not in _PAID_STAGES:
        runtime = replace(runtime, model_client=_not_paid)
    if runtime.trusted is not True:
        return {"stage": stage, "status": "untrusted_invocation"}
    return {"stage": stage, **STAGES[stage](runtime)}


def healthy(report: Mapping) -> bool:
    return (
        report["status"] in _HEALTHY
        and report.get("archive_settled", True) is True
        and report.get("claim_update_confirmed", True) is True
    )


def _trusted(env: Mapping[str, str]) -> bool:
    return (
        env.get("GITHUB_REPOSITORY") == REPOSITORY
        and env.get("GITHUB_REF") == "refs/heads/main"
        and env.get("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch")
        and bool(env.get("GITHUB_RUN_ID"))
    )


def from_environment(env: Mapping[str, str]) -> Runtime:
    """Read each credential only when the stage that owns it needs it."""
    return Runtime(
        clock=lambda: datetime.now(timezone.utc),
        read_switch=lambda: env.get(SWITCH),
        trusted=_trusted(env),
        run_id=env.get("GITHUB_RUN_ID", ""),
        archive=DigestArchive(f"https://github.com/{REPOSITORY}"),
        legacy_ledger=LEGACY_LEDGER,
        sources=morning_adapters,
        model_client=lambda: OpenAI(
            api_key=env["OPENAI_API_KEY"], max_retries=1, timeout=60.0
        ),
        transport=lambda: partial(
            send_telegram_message, env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"]
        ),
    )


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=STAGES)
    stage = parser.parse_args(argv).stage
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = run(stage, from_environment(env))
    except Exception:
        report = {"stage": stage, "status": "unavailable"}
    finally:
        logging.disable(previous)
    print(json.dumps(report, sort_keys=True))
    return 0 if healthy(report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
