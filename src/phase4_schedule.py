"""Bind shadow runs to one Chicago slot and a bounded five-day window."""

import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from src.shadow_collection import SHADOW_COLLECTION_TIMES

# Historical replay fixtures use the original December calendar.
CLOUD_START = date(2026, 12, 19)
CLOUD_LAST = date(2026, 12, 23)
EXPANDED_START = date(2027, 1, 1)
EXPANDED_LAST = date(2027, 1, 5)
CT = ZoneInfo("America/Chicago")
TIMES = {
    "collect": (*SHADOW_COLLECTION_TIMES, time(4, 30)),
    "process": (time(5), time(5, 45)),
    "recover": (time(6, 30), time(7, 5)),
    "deliver": (time(7, 30), time(7, 45)),
}
CLOSE = {"process": time(6, 30), "recover": time(7, 30), "deliver": time(8)}


def instant(day: date, at: time) -> datetime:
    return datetime.combine(day, at, CT).astimezone(timezone.utc)


def cron(stage: str, slot: datetime) -> str:
    hours = str(slot.hour)
    if stage == "collect" and slot.minute == 0:
        hours = ",".join(map(str, range(slot.hour % 4, 24, 4)))
    return f"{slot.minute} {hours} * * *"


def resolve(
    stage: str, created: datetime, now: datetime, start: date, schedule: str | None
) -> datetime | None:
    if created.utcoffset() is None or now.utcoffset() is None or now < created:
        raise ValueError("Invalid run clock")
    day = created.astimezone(CT).date()
    # Independent opt-in only for prospective collection before this window.
    warmup_start = EXPANDED_START - timedelta(days=3)
    warmup = (
        stage == "collect"
        and start == EXPANDED_START
        and warmup_start <= day < start
        and os.getenv("PHASE4_WARMUP_DATE") == str(warmup_start)
        and os.getenv("PHASE4_OPERATOR") in ("verify", "cloud")
    )
    if not warmup and not start <= day < start + timedelta(days=5):
        return None
    slots = [instant(day, t) for t in TIMES[stage]]
    candidates = [
        s
        for s in slots
        if s <= created and (schedule is None or cron(stage, s) == schedule)
    ]
    if not candidates:
        if schedule is None:
            raise ValueError("Early dispatch")
        return None
    slot = max(candidates)
    if warmup and now >= slot + timedelta(minutes=15):
        return None
    # On an offset change the other seasonal cron can also describe midnight.
    # Only original creation determines the occurrence. A stale rerun still fails.
    if (
        stage == "collect"
        and schedule is not None
        and created - slot >= timedelta(hours=2)
    ):
        return None
    end = (
        slot + timedelta(hours=2) if stage == "collect" else instant(day, CLOSE[stage])
    )
    if now >= end or now.astimezone(CT).date() != day:
        raise ValueError("Stale run")
    return slot
