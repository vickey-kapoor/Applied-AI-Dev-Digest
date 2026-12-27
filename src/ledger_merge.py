"""Combine digest ledger rows from two histories without losing evidence."""

import json
from collections.abc import Iterable

from src.digest_archive import ledger
from src.json_exporter import _entry_local_date


def _rank(row: dict) -> int:
    """Order rows by how strongly they say a message may have arrived."""
    if row["telegram_sent"]:
        return 2
    return 1 if row.get("delivery_status") == "ambiguous_delivery" else 0


def merge_rows(existing: list[dict], incoming: Iterable[dict]) -> tuple[list, dict]:
    """Add missing days and return the rows, newest first, with a change report.

    Existing rows stay exactly as they are, with one exception: a row with
    stronger delivery evidence replaces a weaker one for the same day. Two
    different items that may both have been sent on one day need a person.
    """
    rows = list(existing)
    report: dict[str, list[str]] = {
        "added": [],
        "upgraded": [],
        "unchanged": [],
        "kept_existing": [],
    }
    for row in sorted(incoming, key=_entry_local_date):
        day = _entry_local_date(row)
        same = [prior for prior in rows if _entry_local_date(prior) == day]
        if row in same:
            report["unchanged"].append(day)
            continue
        if len(same) > 1:
            raise ValueError(f"Several ledger rows already exist for {day}")
        if not same:
            index = next(
                (i for i, prior in enumerate(rows) if _entry_local_date(prior) < day),
                len(rows),
            )
            rows.insert(index, row)
            report["added"].append(day)
            continue
        (prior,) = same
        if (
            _rank(prior)
            and _rank(row)
            and prior.get("top_paper_id") != row.get("top_paper_id")
        ):
            raise ValueError(f"Two different items may have been sent on {day}")
        if _rank(row) > _rank(prior):
            # Rows from main lack the event identity that finds later copies.
            identity = prior.get("canonical_event_id")
            keep = identity and prior.get("top_paper_id") == row.get("top_paper_id")
            rows[rows.index(prior)] = (
                {"canonical_event_id": identity, **row} if keep else row
            )
            report["upgraded"].append(day)
        else:
            report["kept_existing"].append(day)
    _verify(existing, rows, set(report["upgraded"]))
    return rows, report


def _verify(before: list[dict], after: list[dict], upgraded: set[str]) -> None:
    """Refuse any result that dropped, changed or weakened an existing row."""
    ledger(json.dumps({"digests": after}).encode())
    for row in before:
        if row in after:
            continue
        day = _entry_local_date(row)
        if day not in upgraded or not any(
            _entry_local_date(new) == day and _rank(new) > _rank(row) for new in after
        ):
            raise ValueError(f"The ledger row for {day} would be lost")
