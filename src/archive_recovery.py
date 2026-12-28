"""Notice when digest-state lost confirmed records, and put them back.

A receipt in Redis says that a day once reached the branch, not that it is still
there. Every known delivery is also remembered without expiry, so an archive that
forgot one can never look like a clear history.
"""

import json
from collections.abc import Callable
from datetime import date, timedelta

from src import archive_batch
from src.collection_store import _hash
from src.delivery_audit import reconcile_delivery_audit
from src.digest_archive import AUDIT, LEDGER, _lines, ledger
from src.git_digest_archive import DigestArchive
from src.json_exporter import _entry_local_date
from src.kv_client import kv_compare_and_set_persistent, kv_get_raw, kv_set_if_absent
from src.openai_call import unique_fields
from src.pending_archive import pending_archive_events, recorded_archive_events

# Receipts last 14 days after confirmation.
RECEIPT_DAYS = 13


def _key(namespace: str) -> str:
    return f"archive:deliveries:{_hash(namespace)}"


def _known(raw: str | None) -> dict[str, str]:
    known = {} if raw is None else json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(known, dict) or not all(
        item and date.fromisoformat(day) for item, day in known.items()
    ):
        raise ValueError("Invalid record of known deliveries")
    return known


def remember_delivery(namespace: str, day: date, item_id: str) -> None:
    """Record that this item was sent, or may have been, on this day."""
    key = _key(namespace)
    for _ in range(4):
        raw = kv_get_raw(key)
        known = _known(raw)
        if item_id in known:
            return
        known[item_id] = day.isoformat()
        if (
            kv_set_if_absent(key, known)
            if raw is None
            else kv_compare_and_set_persistent(key, raw, known)
        ):
            return
    raise RuntimeError("Known deliveries changed during every write attempt")


def _open_key(namespace: str) -> str:
    return f"archive:open-days:{_hash(namespace)}"


def _open(raw: str | None) -> list[str]:
    days = [] if raw is None else json.loads(raw)
    if not isinstance(days, list) or not all(map(date.fromisoformat, days)):
        raise ValueError("Invalid record of open archive days")
    return days


def open_days(namespace: str) -> list[date]:
    """List days that were staged and not yet seen on the branch, however old."""
    return sorted(map(date.fromisoformat, _open(kv_get_raw(_open_key(namespace)))))


def _change_open_days(namespace: str, change: Callable[[set[str]], set[str]]) -> None:
    key = _open_key(namespace)
    for _ in range(4):
        raw = kv_get_raw(key)
        days = set(_open(raw))
        changed = change(days)
        if changed == days or (
            kv_set_if_absent(key, sorted(changed))
            if raw is None
            else kv_compare_and_set_persistent(key, raw, sorted(changed))
        ):
            return
    raise RuntimeError("Open archive days changed during every write attempt")


def remember_open_day(namespace: str, day: date) -> None:
    """Note a day before it is staged. A staged day has no other index."""
    _change_open_days(namespace, lambda days: days | {day.isoformat()})


def forget_open_days(namespace: str, settled: list[date]) -> None:
    """Drop only days whose staged record is confirmed on the branch."""
    done = {day.isoformat() for day in settled}
    _change_open_days(namespace, lambda days: days - done)


def _missing(namespace: str, files: dict[str, bytes]) -> dict[str, str]:
    present = {
        row.get("top_paper_id")
        for row in ledger(files[LEDGER])
        if row["telegram_sent"] or row.get("delivery_status") == "ambiguous_delivery"
    }
    known = _known(kv_get_raw(_key(namespace)))
    return {item: day for item, day in known.items() if item not in present}


def missing_days(namespace: str, archive: DigestArchive) -> list[date]:
    """List the days of known deliveries that the branch does not hold."""
    lost = _missing(namespace, archive.read_files()).values()
    return sorted({date.fromisoformat(day) for day in lost})


def restore_confirmed(namespace: str, archive: DigestArchive, today: date) -> None:
    """Replay confirmed days and audit events that the branch no longer holds."""
    files = archive.read_files()
    lost = {date.fromisoformat(day) for day in _missing(namespace, files).values()}
    recent = {today - timedelta(days=back) for back in range(RECEIPT_DAYS + 1)}
    present = {_entry_local_date(row) for row in ledger(files[LEDGER])}
    audited = {row["event_id"] for row in _lines(files[AUDIT])}
    for day in sorted(lost | recent):
        if day.isoformat() not in present:
            archive_batch.republish_day(namespace, day, archive)
        pending = pending_archive_events(namespace, day)
        events = [
            event
            for event in recorded_archive_events(namespace, day)
            if event not in pending and event._record()["event_id"] not in audited
        ]
        if events:
            current = archive.read_history()
            updated = reconcile_delivery_audit(current.content, events)
            if updated != current.content and not archive.write_history(
                current.commit, updated
            ):
                raise RuntimeError("digest-state moved while it was being restored")


def require_known_deliveries(
    namespace: str, archive: DigestArchive, before: date
) -> None:
    """Fail closed when an earlier delivery is missing. A person must restore it."""
    missing = [
        item
        for item, day in _missing(namespace, archive.read_files()).items()
        if day < before.isoformat()
    ]
    if missing:
        raise RuntimeError(f"digest-state lost {len(missing)} known deliveries")
