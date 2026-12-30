"""What every stage of the morning path shares: its clock, days and archive."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from functools import partial
from pathlib import Path

from openai import OpenAI

from src.archive_recovery import open_days
from src.collect_digest import collection_run_id
from src.collection_runner import SourceAdapter, read_run
from src.collection_schedule import expected_collection_slots
from src.constants import MORNING_NAMESPACE
from src.daily_snapshot import _CHICAGO, _LOOKBACK
from src.failure_notes import note
from src.git_digest_archive import DigestArchive
from src.missed_day import close_if_missed, read_missed
from src.morning_archive import (
    Settlement,
    day_is_closed,
    settle_day,
    settle_previous_days,
)
from src.other_sender import read_other_deliveries
from src.preparation_state import read_preparation
from src.prepared_delivery import (
    Transport,
)

NAMESPACE = MORNING_NAMESPACE
# A trial morning prepares a brief that nobody receives. src/morning_trial.py runs it.
TRIAL_NAMESPACE = "digest-trial-v1"
ACTIVE = "morning"

COLLECTION_TIMES = (*(time(hour) for hour in range(0, 24, 4)), time(4, 30))
PREPARE_AT = time(5)
RECOVER_AT = time(6, 30)
DELIVER_AT = time(7, 30)
DELIVERY_CLOSES = time(8)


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
    credentials: frozenset[str] = frozenset()
    namespace: str = NAMESPACE

    @property
    def keeps_records(self) -> bool:
        """Only the production path may write the archive or close a day."""
        return self.namespace == NAMESPACE

    def active(self) -> bool:
        """Any missing, unreadable or different value means this path is off.

        GitHub fixes the value when a job starts. A later change cannot stop a
        running job, so drain running jobs before relying on a new value.
        """
        try:
            return self.read_switch() == ACTIVE
        except Exception:
            return False

    def now(self) -> datetime:
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("The morning clock must include a timezone")
        return now.astimezone(timezone.utc)


def instant(day: date, at: time) -> datetime:
    return datetime.combine(day, at, _CHICAGO).astimezone(timezone.utc)


def today(now: datetime) -> date:
    return now.astimezone(_CHICAGO).date()


def slots(cutoff: datetime) -> tuple[datetime, ...]:
    return expected_collection_slots(cutoff - _LOOKBACK, cutoff, COLLECTION_TIMES)


def close_missed(runtime: Runtime, day: date) -> dict | None:
    """Record a day that ended without a send, unless a ledger proves otherwise."""
    if not runtime.keeps_records:
        return None

    def closed_elsewhere() -> bool:
        return day.isoformat() in read_other_deliveries(
            runtime.namespace
        ) or day_is_closed(day, runtime.archive, runtime.legacy_ledger)

    return close_if_missed(
        runtime.namespace,
        day,
        runtime.now(),
        preparation_closed=instant(day, DELIVER_AT),
        delivery_closed=instant(day, DELIVERY_CLOSES),
        closed_elsewhere=closed_elsewhere,
    )


def _operated(runtime: Runtime, day: date) -> bool:
    """Ignore days before this path collected evidence for that morning."""
    start, end = instant(day, time(0)), instant(day, PREPARE_AT)
    return (
        read_preparation(runtime.namespace, day) is not None
        or any(
            read_run(runtime.namespace, collection_run_id(slot)) is not None
            for slot in expected_collection_slots(start, end, COLLECTION_TIMES)
        )
        # The records above expire. An open day was prepared or attempted.
        or day in open_days(runtime.namespace)
    )


def _close_previous(runtime: Runtime, day: date) -> bool:
    """Record a day that no delivery run ever closed. True means newly closed."""
    if read_missed(runtime.namespace, day) is not None or not _operated(runtime, day):
        return False
    return close_missed(runtime, day) is not None


def settle_previous(runtime: Runtime) -> bool:
    if not runtime.keeps_records:
        return True
    now = runtime.now()
    try:
        settle_previous_days(
            runtime.namespace,
            runtime.archive,
            today=today(now),
            now=now,
            run_id=runtime.run_id,
            close_missed=partial(_close_previous, runtime),
        )
    except Exception as error:
        note(error)
        return False
    return True


def settle_today(runtime: Runtime, day: date) -> bool:
    if not runtime.keeps_records:
        return True
    now = runtime.now()
    try:
        return (
            settle_day(
                runtime.namespace,
                day,
                runtime.archive,
                today=today(now),
                now=now,
                run_id=runtime.run_id,
            )
            is not Settlement.UNRESOLVED
        )
    except Exception as error:
        note(error)
        return False


def missed_report(runtime: Runtime, day: date) -> dict:
    missed = read_missed(runtime.namespace, day)
    if missed is None:
        raise RuntimeError("Missed delivery record disappeared")
    return {
        "status": "missed",
        "reason": missed["reason"],
        "archive_settled": settle_today(runtime, day),
    }
