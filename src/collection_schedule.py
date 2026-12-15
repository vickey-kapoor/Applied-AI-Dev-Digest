"""Enumerate expected collection slots independently of stored results."""

from collections.abc import Iterable
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

_CHICAGO = ZoneInfo("America/Chicago")


def expected_collection_slots(
    start: datetime, cutoff: datetime, local_times: Iterable[time]
) -> tuple[datetime, ...]:
    """Return unique, ordered UTC slots within the inclusive collection window.

    The caller supplies Chicago wall-clock times. A spring-forward gap has
    no corresponding slot, and both instants of a repeated fall-back time
    are included. Slots do not depend on which collection runs exist.
    """
    if start.utcoffset() is None or cutoff.utcoffset() is None:
        raise ValueError("Collection window endpoints must include a timezone")
    start, cutoff = start.astimezone(timezone.utc), cutoff.astimezone(timezone.utc)
    if start > cutoff:
        raise ValueError("Collection window starts after the cutoff")

    times = set(local_times)
    if not times or any(value.tzinfo is not None for value in times):
        raise ValueError("Supply Chicago wall-clock times without offsets")

    first_day = start.astimezone(_CHICAGO).date()
    last_day = cutoff.astimezone(_CHICAGO).date()
    slots = set()
    for offset in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        for clock in times:
            wall_time = datetime.combine(day, clock)
            for fold in (0, 1):
                local = wall_time.replace(tzinfo=_CHICAGO, fold=fold)
                utc_slot = local.astimezone(timezone.utc)
                if (
                    start <= utc_slot <= cutoff
                    and utc_slot.astimezone(_CHICAGO).replace(tzinfo=None) == wall_time
                ):
                    slots.add(utc_slot)
    return tuple(sorted(slots))
