"""Show what is known about one day's delivery. Reads only, and cannot unlock.

    python -m src.morning_status --day 2027-01-04

Exit codes: 0 nothing for a person to do, 1 something could not be read, 2 a
person must decide. An unreadable store never means that nothing was sent.
"""

import argparse
import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

from src import archive_batch
from src.daily_snapshot import _CHICAGO
from src.delivery_intent import read_delivery_intent
from src.digest_archive import _lines
from src.digest_claim import KNOWN_STATUSES, claim_key
from src.git_digest_archive import DigestArchive
from src.json_exporter import _entry_local_date
from src.kv_client import kv_get_raw
from src.missed_day import read_missed
from src.morning import NAMESPACE, REPOSITORY
from src.openai_call import unique_fields
from src.pending_archive import pending_archive_events, recorded_archive_events
from src.preparation_state import read_preparation

# A send takes seconds. An older open claim belongs to a run that stopped.
_IN_PROGRESS = timedelta(minutes=15)
_POSSIBLY_SENT = {"delivered", "ambiguous_delivery"}
_CLAIM_OUTCOMES = {
    "delivered": "delivered",
    "ambiguous_delivery": "ambiguous_delivery",
    "pre_delivery_failed": "proven_non_delivery",
}

# Actions for a person first, then what the next run resolves by itself.
_PERSON = {
    "conflicting_evidence": "Records disagree. Check Telegram for this day before "
    "any other step, and do not resend.",
    "uncertain_delivery": "The message may have arrived. Check Telegram for this day, "
    "and do not resend.",
    "interrupted_send": "A run stopped while it could have been sending. Check "
    "Telegram for this day, and do not resend.",
    "evidence_expiring": "This outcome is not archived, and its source records last "
    "7 days. Investigate the archive failure now.",
}
_AUTOMATIC = {
    "send_in_progress": "A run may be sending now. Wait 15 minutes and look again.",
    "previous_day_open": "Yesterday's attempt is still open and blocks this day. "
    "Inspect yesterday.",
    "archive_pending": "Run the archive stage. It cannot send.",
    "missed": "No message was sent and the day is closed. No resend.",
}


def _claim(day: date) -> dict | None:
    raw = kv_get_raw(claim_key(day.isoformat()))
    if raw is None:
        return None
    claim = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(claim, dict) or claim.get("status") not in KNOWN_STATUSES:
        raise ValueError("Unreadable delivery claim")
    if datetime.fromisoformat(claim["at"]).utcoffset() is None:
        raise ValueError("Delivery claim time has no timezone")
    return claim


def _attempts(day: date) -> list[dict]:
    pending = pending_archive_events(NAMESPACE, day)
    attempts: dict[str, list[dict]] = {}
    for event in recorded_archive_events(NAMESPACE, day):
        attempts.setdefault(event.attempt_id, []).append(
            {
                "event": event.event_type,
                "at": event.occurred_at.isoformat(),
                "archived": event not in pending,
            }
        )
    return [{"attempt": key[:8], "events": rows} for key, rows in attempts.items()]


def _batch(day: date) -> dict | None:
    key = archive_batch._key(NAMESPACE, day)
    raw = kv_get_raw(key)
    return None if raw is None else archive_batch._load(raw, key)


def _archived(archive: DigestArchive, day: date) -> dict:
    rows = [r for r in archive.read_ledger() if _entry_local_date(r) == str(day)]
    audit = [
        row["event_type"]
        for row in _lines(archive.read_history().content.encode())
        if row["day"] == str(day) and row["event_type"] != "claimed"
    ]
    fields = ("delivery_status", "telegram_sent", "abstention_reason", "missed_reason")
    return {
        "ledger": [{k: row[k] for k in fields if k in row} for row in rows],
        "audit_outcomes": audit,
    }


def _cases(day: date, now: datetime, found: dict) -> list[str]:
    claim, fence = found["claim"], found["intent"]
    attempts, batch = found["attempts"] or [], found["batch"]
    archived = found["archive"] or {"ledger": [], "audit_outcomes": []}
    outcomes = set(archived["audit_outcomes"])
    outcomes |= {
        event["event"]
        for attempt in attempts
        for event in attempt["events"]
        if event["event"] != "claimed"
    }
    outcomes |= {
        row.get("delivery_status") or ("delivered" if row["telegram_sent"] else "")
        for row in archived["ledger"]
    }
    proof = None if fence is None else fence[1]
    if proof is not None:
        outcomes.add(proof.outcome.value)
    status = None if claim is None else claim["status"]
    if status in _CLAIM_OUTCOMES:
        outcomes.add(_CLAIM_OUTCOMES[status])
    if found["missed"]:
        outcomes.add("missed")

    cases = []
    possible = outcomes & _POSSIBLY_SENT
    # A rejected first attempt and a delivered retry agree with each other.
    if len(possible) > 1 or (possible and outcomes & {"skipped", "missed", "failed"}):
        cases.append("conflicting_evidence")
    elif "ambiguous_delivery" in possible:
        cases.append("uncertain_delivery")
    resolved = attempts and all(
        any(event["event"] != "claimed" for event in attempt["events"])
        for attempt in attempts
    )
    open_intent = fence is not None and proof is None and not resolved
    if status in {"claimed", "sending"}:
        age = now - datetime.fromisoformat(claim["at"])
        cases.append("send_in_progress" if age < _IN_PROGRESS else "interrupted_send")
    elif open_intent and status is None:
        cases.append("interrupted_send")
    unarchived = (
        (fence is not None and proof is None)
        or (batch is not None and batch["commit"] is None)
        or any(not e["archived"] for a in attempts for e in a["events"])
    )
    if unarchived and "send_in_progress" not in cases:
        cases.append("archive_pending")
        if batch is None and now.astimezone(_CHICAGO).date() - day > timedelta(days=4):
            cases.append("evidence_expiring")
    previous = found["previous_claim"]
    if previous is not None and (
        previous["status"] == "sending" or previous.get("crossed_midnight") is True
    ):
        cases.append("previous_day_open")
    if found["missed"]:
        cases.append("missed")
    return cases


def inspect(day: date, now: datetime, archive: DigestArchive) -> dict:
    """Collect every record of one day. Each unreadable part is named."""
    readers: dict[str, Callable[[], object]] = {
        "claim": lambda: _claim(day),
        "previous_claim": lambda: _claim(day - timedelta(days=1)),
        "preparation": lambda: read_preparation(NAMESPACE, day),
        "missed": lambda: read_missed(NAMESPACE, day),
        "intent": lambda: read_delivery_intent(NAMESPACE, day),
        "attempts": lambda: _attempts(day),
        "batch": lambda: _batch(day),
        "archive": lambda: _archived(archive, day),
    }
    found: dict = {}
    unreadable = []
    for name, read in readers.items():
        try:
            found[name] = read()
        except Exception:
            found[name] = None
            unreadable.append(name)
    cases = _cases(day, now, found)
    claim, fence = found["claim"], found["intent"]
    prepared, batch, missed = found["preparation"], found["batch"], found["missed"]
    return {
        "day": day.isoformat(),
        "unreadable": unreadable,
        "needs_person": any(case in _PERSON for case in cases),
        "cases": {case: {**_PERSON, **_AUTOMATIC}[case] for case in cases},
        "claim": claim
        and {
            "status": claim["status"],
            "at": claim["at"],
            "crossed_midnight": claim.get("crossed_midnight") is True,
            "matches_morning_attempt": fence is not None
            and claim.get("payload_hash") == fence[0].payload_sha256,
        },
        "preparation": prepared
        and {
            "status": prepared["status"],
            "attempts": prepared["attempts"],
            "reason": prepared.get("reason"),
        },
        "missed": missed and missed["reason"],
        "intent": fence
        and {
            "attempt": fence[0].attempt_id[:8],
            "topic": fence[0].canonical_event_id,
            "archived_outcome": fence[1] and fence[1].outcome.value,
            "archive_commit": fence[1] and fence[1].git_commit,
        },
        "attempts": found["attempts"],
        "batch": batch and {"staged": True, "commit": batch["commit"]},
        "archive": found["archive"],
    }


def exit_code(report: dict) -> int:
    if report["needs_person"]:
        return 2
    return 1 if report["unreadable"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--day", type=date.fromisoformat, help="default: today")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = inspect(
            args.day or now.astimezone(_CHICAGO).date(),
            now,
            DigestArchive(f"https://github.com/{REPOSITORY}"),
        )
    finally:
        logging.disable(previous)
    print(json.dumps(report, indent=2))
    return exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
