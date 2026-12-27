"""Settle morning outcomes in digest-state and read them back for selection.

Nothing here can send a message or reopen a day. Every function either confirms
the archive or raises, so a caller never mistakes missing history for a clear one.
"""

import json
import subprocess
from collections.abc import Callable
from datetime import date, datetime, timedelta
from enum import Enum
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from src import archive_batch
from src.archive_recovery import (
    forget_open_days,
    missing_days,
    open_days,
    remember_delivery,
    remember_open_day,
    require_known_deliveries,
    restore_confirmed,
)
from src.archive_replay import replay_delivery_audit
from src.collection_store import read_revision
from src.daily_snapshot import read_snapshot
from src.delivery_audit import DeliveryAuditEvent, EventType, _read_record
from src.delivery_intent import (
    ArchivedIntent,
    DeliveryIntent,
    TerminalOutcome,
    confirm_delivery_intent,
    read_delivery_intent,
)
from src.digest_archive import (
    LEDGER,
    PRINT,
    bootstrap,
    delivered_identities,
    ledger,
    legacy_item_ids,
)
from src.digest_claim import PREPARED_OWNER, claim_key, settle_open_claim
from src.editorial_scope import BRIEF_NAMES
from src.event_match import _headline, archive_print
from src.git_digest_archive import DigestArchive
from src.json_exporter import _entry_local_date, _paper_id_for_item
from src.kv_client import kv_get_raw
from src.missed_day import read_missed
from src.openai_call import unique_fields
from src.other_sender import read_other_deliveries, remember_other_delivery
from src.pending_archive import (
    enqueue_archive_event,
    pending_archive_events,
    recorded_archive_events,
)
from src.preparation_state import read_preparation
from src.prepare_snapshot import decode_evidence

LEGACY_LEDGER = Path("data/digests.json")
# Preparation records, which describe an unarchived day, last 14 days.
SETTLE_DAYS = 13
# Copies of an article appear within weeks. A longer memory would mostly add
# chances to confuse two events that share a headline.
COPY_DAYS = 90
_MAX_TITLE = 300

_CLAIM_EVENTS: dict[str, EventType] = {
    "delivered": "delivered",
    "ambiguous_delivery": "ambiguous_delivery",
    "pre_delivery_failed": "proven_non_delivery",
}
_CLAIM_STATUSES: dict[str, str] = {
    event: status for status, event in _CLAIM_EVENTS.items()
}
_ELIGIBLE = {"selected", "lower-ranked", "grounding-rejected"}


class Settlement(Enum):
    NOTHING = "nothing"  # No outcome has been recorded for this day.
    UNRESOLVED = "unresolved"  # An attempt may still be in progress today.
    SETTLED = "settled"  # The outcome is confirmed in digest-state.


def _staged(namespace: str, day: date) -> bool:
    return kv_get_raw(archive_batch._key(namespace, day)) is not None


def _infer_outcome(
    intent: DeliveryIntent, today: date, now: datetime
) -> DeliveryAuditEvent | None:
    """Recover a terminal event that the sender could not queue.

    The claim is the strongest remaining evidence, but only the claim of this
    exact attempt. All attempts of a day share one payload. Without it, today's
    attempt may still be running and an older one stays uncertain.
    """
    raw = kv_get_raw(claim_key(intent.day.isoformat()))
    claim = {} if raw is None else json.loads(raw, object_pairs_hook=unique_fields)
    outcome = _CLAIM_EVENTS.get(str(claim.get("status")))
    at = now
    if (
        outcome is not None
        and claim.get("owner") == PREPARED_OWNER + intent.attempt_id
        and claim.get("payload_hash") == intent.payload_sha256
    ):
        at = datetime.fromisoformat(claim["at"])
    elif intent.day < today:
        outcome = "ambiguous_delivery"
    else:
        return None
    return DeliveryAuditEvent(
        intent.day,
        intent.attempt_id,
        outcome,
        at,
        intent.payload_sha256,
        intent.canonical_event_id,
    )


def _ledger_id(canonical: str, source_url: str) -> str:
    """Store the ID that the legacy sender would recognize after a rollback."""
    ids = legacy_item_ids(canonical, source_url)
    source_id = _paper_id_for_item({"url": source_url})
    other = ids - {source_id, _paper_id_for_item({"url": canonical})}
    if len(ids) == 1:
        return next(iter(ids))
    return min(other) if other else source_id


def _title(record: dict[str, str | bool]) -> str:
    """Take the headline from the evidence. Later copies are matched against it."""
    headline, _ = _headline(str(record["evidence"]))
    title = headline[:_MAX_TITLE].strip()
    return title or str(record["canonical_id"])


def _candidates(namespace: str, day: date, prepared: dict) -> list[dict]:
    snapshot = read_snapshot(namespace, day)
    if snapshot is None or snapshot["id"] != prepared["snapshot_id"]:
        raise ValueError("Archived day lost its frozen snapshot")
    decisions = prepared["editorial"]["decisions"]
    rows = []
    for revision in snapshot["inputs"]["revisions"]:
        record = read_revision(namespace, revision)
        reason = decisions.get(revision, "not-assessed")
        rows.append(
            {
                "id": revision,
                "date": day.isoformat(),
                "source": urlsplit(str(record["source_url"])).hostname,
                "title": _title(record),
                "canonical_url": record["source_url"],
                "focus_area_match": reason in _ELIGIBLE,
                "ranker_decision": "selected" if reason == "selected" else "rejected",
                "rejection_reason": "" if reason == "selected" else reason,
                "provenance": record["extraction_method"],
            }
        )
    return rows


def _stage_missed(namespace: str, day: date, run_id: str, missed: dict) -> None:
    try:
        prepared = read_preparation(namespace, day)
        candidates = (
            _candidates(namespace, day, prepared)
            if prepared is not None and prepared["status"] == "ready"
            else []
        )
    except (KeyError, TypeError, ValueError):
        # The brief was never sent. A damaged or expired record of it must not
        # stop the day from being closed, or it would block every later morning.
        candidates = []
    remember_open_day(namespace, day)
    archive_batch.enqueue_day(
        namespace,
        day,
        entry={
            "date": day.isoformat(),
            "local_date": day.isoformat(),
            "run_at": missed["recorded_at"],
            "workflow_run_id": run_id,
            "papers_fetched": len(candidates),
            "top_paper_id": "",
            "telegram_sent": False,
            "delivery_status": "missed",
            "missed_reason": missed["reason"],
        },
        candidates=candidates,
    )


def _stage_day(
    namespace: str,
    day: date,
    run_id: str,
    prepared: dict,
    events: tuple[DeliveryAuditEvent, ...],
) -> None:
    candidates = _candidates(namespace, day, prepared)
    entry = {
        "date": day.isoformat(),
        "local_date": day.isoformat(),
        "workflow_run_id": run_id,
        "papers_fetched": len(candidates),
        "top_paper_id": "",
        "telegram_sent": False,
    }
    detail = None
    if not events:
        entry.update(
            run_at=prepared["finished_at"],
            delivery_status="skipped",
            abstention_reason=prepared["reason"],
        )
        snapshot = read_snapshot(namespace, day)
        if snapshot is None:
            raise ValueError("Quiet day lost its source coverage")
        detail = {"coverage": snapshot["inputs"]["coverage"]}
    else:
        # Earlier attempts on this day can only be proven non-deliveries.
        (terminal,) = [
            event
            for event in events
            if event.event_type not in {"claimed", "proven_non_delivery"}
        ]
        source = read_revision(namespace, prepared["evidence_revision"])
        if (
            prepared.get("payload_sha256") != terminal.payload_sha256
            or source["canonical_id"] != terminal.canonical_event_id
        ):
            raise ValueError("Delivery evidence does not match the prepared brief")
        delivered = terminal.event_type == "delivered"
        item_id = _ledger_id(str(source["canonical_id"]), str(source["source_url"]))
        remember_delivery(namespace, day, item_id)
        # Lets later mornings recognize this story at another address.
        for row in candidates:
            if row["id"] == prepared["evidence_revision"]:
                row[PRINT] = archive_print(str(source["evidence"]))
        entry.update(
            run_at=terminal._record()["occurred_at"],
            delivery_status=terminal.event_type,
            telegram_sent=delivered,
            canonical_event_id=terminal.canonical_event_id,
            top_paper_id=item_id,
        )
        if delivered:
            editorial = prepared["editorial"]
            detail = {
                "brief": {
                    short: editorial["brief"][name]
                    for short, name in BRIEF_NAMES.items()
                },
                "focus_area": editorial["focus_area"],
                "policy_version": editorial["policy_version"],
                "provenance": (
                    f"{source['extraction_method']}; "
                    f"verifier {prepared['verifier_version']}"
                ),
                "grounding_passed": editorial["grounding_report"][
                    "deterministic_checks_passed"
                ],
                "evidence_revision": prepared["evidence_revision"],
            }
    remember_open_day(namespace, day)
    archive_batch.enqueue_day(
        namespace, day, entry=entry, candidates=candidates, detail=detail, events=events
    )


def _outcomes(intent: DeliveryIntent, events: list[DeliveryAuditEvent]) -> list[str]:
    return [
        event.event_type
        for event in events
        if event.attempt_id == intent.attempt_id and event.event_type != "claimed"
    ]


def _archived_outcomes(intent: DeliveryIntent, content: str) -> list[str]:
    return [
        row["event_type"]
        for row in map(_read_record, content.splitlines())
        if row["attempt_id"] == intent.attempt_id
        and row["day"] == intent.day.isoformat()
        and row["event_type"] != "claimed"
        and row.get("payload_sha256") == intent.payload_sha256
        and row.get("canonical_event_id") == intent.canonical_event_id
    ]


def _already_archived(intent: DeliveryIntent, archive: DigestArchive) -> bool:
    """An earlier run may have stopped between publishing and confirming.

    When the archive cannot answer, stage the day anyway. Its evidence expires
    within days, a staged day never does, and publishing refuses any conflict.
    """
    try:
        return bool(_archived_outcomes(intent, archive.read_history().content))
    except (OSError, subprocess.SubprocessError):
        return False


def _repair_claim(namespace: str, day: date, today: date) -> None:
    """Close our own claim when its last write was lost.

    The archived outcome of the same attempt settles it on any day. Without a
    request, the claim stays open today, because its run may still be alive.
    Later no run of that day is left, and the intent always precedes a request.
    """
    raw = kv_get_raw(claim_key(day.isoformat()))
    claim = {} if raw is None else json.loads(raw, object_pairs_hook=unique_fields)
    owner = str(claim.get("owner"))
    if claim.get("status") != "sending" or not owner.startswith(PREPARED_OWNER):
        return
    fence = read_delivery_intent(namespace, day)
    events = recorded_archive_events(namespace, day)
    intent, proof = fence or (None, None)
    if intent is not None and proof is not None:
        if day < today or owner == PREPARED_OWNER + intent.attempt_id:
            # An outcome inferred after a crash is dated when it was inferred. The
            # attempt itself stayed within the delivery window of its own day.
            at = max(
                (
                    event.occurred_at
                    for event in events
                    if event.event_type != "ambiguous_delivery"
                ),
                default=None,
            )
            settle_open_claim(
                day,
                _CLAIM_STATUSES[proof.outcome.value],
                at=at or datetime.fromisoformat(claim["at"]),
                owner=owner,
            )
    elif fence is None and not events and day < today:
        settle_open_claim(
            day,
            _CLAIM_STATUSES["proven_non_delivery"],
            at=datetime.fromisoformat(claim["at"]),
            owner=owner,
        )


def _confirm_intent(
    namespace: str, intent: DeliveryIntent, archive: DigestArchive
) -> None:
    """Close the fence only with the exact outcome read back from digest-state."""
    revision = archive.read_history()
    outcomes = _archived_outcomes(intent, revision.content)
    if len(outcomes) != 1 or not confirm_delivery_intent(
        namespace,
        ArchivedIntent(intent, TerminalOutcome(outcomes[0]), revision.commit),
    ):
        raise RuntimeError("Archived delivery outcome was not confirmed")


def settle_day(
    namespace: str,
    day: date,
    archive: DigestArchive,
    *,
    today: date,
    now: datetime,
    run_id: str,
) -> Settlement:
    """Publish one day's recorded outcome. Safe to repeat after any failure."""
    result = _settle_outcome(
        namespace, day, archive, today=today, now=now, run_id=run_id
    )
    _repair_claim(namespace, day, today)
    return result


def _settle_outcome(
    namespace: str,
    day: date,
    archive: DigestArchive,
    *,
    today: date,
    now: datetime,
    run_id: str,
) -> Settlement:
    fence = read_delivery_intent(namespace, day)
    pending = pending_archive_events(namespace, day)
    staged = _staged(namespace, day)
    if fence is None:
        if pending:
            raise ValueError("Delivery events exist without their intent")
        if not staged:
            missed = read_missed(namespace, day)
            prepared = read_preparation(namespace, day)
            if missed is not None:
                _stage_missed(namespace, day, run_id, missed)
            elif prepared is not None and prepared["status"] == "skipped":
                _stage_day(namespace, day, run_id, prepared, ())
            else:
                return Settlement.NOTHING
        archive_batch.replay_day(namespace, day, archive)
        return Settlement.SETTLED

    intent, proof = fence
    if not staged and proof is None and not _already_archived(intent, archive):
        if not _outcomes(intent, pending):
            inferred = _infer_outcome(intent, today, now)
            if inferred is None:
                return Settlement.UNRESOLVED
            enqueue_archive_event(namespace, inferred)
            pending = pending_archive_events(namespace, day)
        if _outcomes(intent, pending) != ["proven_non_delivery"]:
            prepared = read_preparation(namespace, day)
            if prepared is None or prepared["status"] != "ready":
                raise ValueError("Delivered day lost its prepared brief")
            _stage_day(namespace, day, run_id, prepared, tuple(pending))
    archive_batch.replay_day(namespace, day, archive)
    replay_delivery_audit(namespace, day, archive.read_history, archive.write_history)
    if proof is None:
        _confirm_intent(namespace, intent, archive)
    missed = read_missed(namespace, day)
    if missed is not None and not _staged(namespace, day):
        # The rejected attempts are archived now. Add the day they ended in.
        _stage_missed(namespace, day, run_id, missed)
        archive_batch.replay_day(namespace, day, archive)
    return Settlement.SETTLED


def settle_previous_days(
    namespace: str,
    archive: DigestArchive,
    *,
    today: date,
    now: datetime,
    run_id: str,
    close_missed: Callable[[date], bool] = lambda _: False,
) -> None:
    """Archive every earlier outcome before it can influence a new selection.

    The callback returns True after it records a day without any outcome as
    missed, which adds one more record to archive.
    """
    restore_confirmed(namespace, archive, today)
    oldest = today - timedelta(days=SETTLE_DAYS)
    staged = [day for day in open_days(namespace) if day < today]
    for day in sorted({*missing_days(namespace, archive), *staged}):
        if day < oldest:
            # A staged day never expires, unlike the records that would stage it.
            archive_batch.replay_day(namespace, day, archive)
            replay_delivery_audit(
                namespace, day, archive.read_history, archive.write_history
            )
    for back in range(SETTLE_DAYS, 0, -1):
        day = today - timedelta(days=back)
        remember_other_delivery(namespace, day)
        settle = partial(
            settle_day, namespace, day, archive, today=today, now=now, run_id=run_id
        )
        settle()
        if close_missed(day):
            settle()
    # Every one of these was replayed above, or the loop would have raised.
    forget_open_days(namespace, staged)
    require_known_deliveries(namespace, archive, today)


def day_is_closed(day: date, archive: DigestArchive, legacy: Path) -> bool:
    """Check both ledgers for a terminal outcome from either sender."""
    rows = [*archive.read_ledger(), *ledger(legacy.read_bytes())]
    return any(
        _entry_local_date(row) == day.isoformat()
        and (
            row["telegram_sent"]
            or row.get("delivery_status")
            in {"delivered", "ambiguous_delivery", "skipped", "missed"}
        )
        for row in rows
    )


def _unrecorded_deliveries(
    namespace: str, archive: DigestArchive, current: dict[str, bytes]
) -> dict[str, bytes]:
    """Present the other sender's deliveries that reached neither ledger."""
    rows = ledger(current[LEDGER])
    closed = {
        _entry_local_date(row)
        for row in [*archive.read_ledger(), *rows]
        if row["telegram_sent"] or row.get("delivery_status") == "ambiguous_delivery"
    }
    lost = {
        day: record
        for day, record in read_other_deliveries(namespace).items()
        if day not in closed
    }
    if any(
        record["status"] != "delivered" or not record["top_paper_id"]
        for record in lost.values()
    ):
        raise ValueError("Another sender may have sent a story that nothing names")
    sent = [
        {
            "date": day,
            "local_date": day,
            "telegram_sent": True,
            "top_paper_id": record["top_paper_id"],
        }
        for day, record in lost.items()
    ]
    return bootstrap(json.dumps({"digests": [*sent, *rows]}).encode())


def read_selection_history(
    namespace: str, day: date, archive: DigestArchive, legacy: Path
) -> frozenset[str]:
    """Return delivered event IDs for the frozen pool from both ledgers.

    The current sender keeps writing data/digests.json until cutover, after the
    archive was copied from it, so neither ledger is complete on its own. Copies
    of an archived delivery at another address are returned as delivered too.
    """
    snapshot = read_snapshot(namespace, day)
    if snapshot is None:
        raise ValueError("Selection history requires a frozen snapshot")
    # One event can have several URLs. Each layer holds one URL per event.
    layers: list[dict[str, dict]] = [{}]
    pool = []
    for revision in snapshot["inputs"]["revisions"]:
        record = read_revision(namespace, revision)
        key, item = str(record["canonical_id"]), {"url": record["source_url"]}
        pool.append(decode_evidence(revision, record))
        for layer in layers:
            if layer.setdefault(key, item) == item:
                break
        else:
            layers.append({key: item})
    since = (day - timedelta(days=COPY_DAYS)).isoformat()
    copies = archive.read_delivered_copies(pool, since)
    current = bootstrap(legacy.read_bytes())
    others = _unrecorded_deliveries(namespace, archive, current)
    return frozenset(copies).union(
        *(
            archive.read_delivered_identities(layer)
            | delivered_identities(current, layer)
            | delivered_identities(others, layer)
            for layer in layers
        )
    )
