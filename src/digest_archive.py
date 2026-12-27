"""Data-only digest-state snapshots. No network calls or delivery side effects."""

import json
import re
from hashlib import sha256
from datetime import date, datetime

from src.constants import ANTHROPIC_RELEASE_NOTES_URL, OPENAI_CHANGELOG_URL
from src.delivery_audit import (
    DeliveryAuditEvent,
    reconcile_delivery_audit,
    _unique_keys,
)
from src.editorial_selection import Domain
from src.event_match import Event, read_archive_print
from src.grounding import canonicalize_url
from src.json_exporter import _entry_local_date, _paper_id_for_item
from src.prepared_brief import DRAFT_FIELDS, render_brief
from src.url_guard import check_url_shape

LEDGER = "digests.json"
HISTORY = "digest_history.jsonl"
QUIET = "abstentions.jsonl"
AUDIT = "delivery_audit.jsonl"
REQUIRED = (LEDGER, HISTORY, QUIET, AUDIT)
# Only the delivered candidate carries it, so later copies can be recognized.
PRINT = "event_fingerprint"


def _dump(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode()


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.strip() == value


def ledger(raw: bytes) -> list[dict]:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict) or not isinstance(obj.get("digests"), list):
        raise ValueError("Invalid digest ledger")
    rows = obj["digests"]
    if not rows:
        raise ValueError("Empty digest ledger")
    for row in rows:
        if not isinstance(row, dict) or type(row.get("telegram_sent")) is not bool:
            raise ValueError("Invalid delivery flag")
        date.fromisoformat(row["date"])
        date.fromisoformat(_entry_local_date(row))
        status = row.get("delivery_status")
        if status not in (
            None,
            "delivered",
            "skipped",
            "missed",
            "failed",
            "ambiguous_delivery",
        ):
            raise ValueError("Unknown delivery outcome")
        if status and (status == "delivered") != row["telegram_sent"]:
            raise ValueError("Conflicting delivery outcome")
        if row["telegram_sent"] and not _text(row.get("top_paper_id")):
            raise ValueError("Delivered item requires a stable identity")
    _dump(obj)  # Reject non-finite JSON even in legacy fields.
    return rows


def _lines(raw: bytes) -> list[dict]:
    rows = [
        json.loads(line, object_pairs_hook=_unique_keys)
        for line in raw.decode().splitlines()
    ]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid archive row")
    return rows


def bootstrap(raw: bytes) -> dict[str, bytes]:
    """Retain every original byte. Backfill only explicit, reasoned skips."""
    rows = ledger(raw)
    quiet = b""
    for row in rows:
        if row.get("delivery_status") == "skipped" and _text(
            row.get("abstention_reason")
        ):
            quiet += _dump(
                dict(
                    date=_entry_local_date(row),
                    abstention_reason=row["abstention_reason"],
                    papers_fetched=row.get("papers_fetched"),
                )
            )
    return {LEDGER: raw, HISTORY: b"", AUDIT: b"", QUIET: quiet}


def sent_ids(files: dict[str, bytes]) -> frozenset[str]:
    """Block selection while confirmed audit evidence is ahead of the ledger."""
    delivered = [row for row in ledger(files[LEDGER]) if row["telegram_sent"]]
    identities = {
        (_entry_local_date(row), row["canonical_event_id"])
        for row in delivered
        if _text(row.get("canonical_event_id"))
    }
    audit = reconcile_delivery_audit(files[AUDIT].decode(), [])
    for event in _lines(audit.encode()):
        if (
            event["event_type"] in {"delivered", "reconciled_delivered"}
            and (event["day"], event.get("canonical_event_id")) not in identities
        ):
            raise ValueError("Confirmed audit delivery missing from digest ledger")
    return frozenset(row["top_paper_id"] for row in delivered)


def legacy_item_ids(canonical: str, source_url: str) -> frozenset[str]:
    """Return ledger IDs the legacy sender could have stored for this evidence."""
    prefix = {
        OPENAI_CHANGELOG_URL: "openai-changelog:",
        ANTHROPIC_RELEASE_NOTES_URL: "anthropic-release-notes:",
    }.get(source_url)
    if prefix and canonical.startswith(prefix):
        # Many entries share this page, so its URL identifies none of them.
        return frozenset({_paper_id_for_item({"identity": canonical})})
    urls = {canonical, source_url}
    paper = re.fullmatch(
        r"https://arxiv\.org/abs/([0-9]{4}\.[0-9]{4,5}(?:v[1-9][0-9]*)?)", source_url
    )
    if paper and canonical == source_url:
        # The legacy sender linked the Hugging Face page, not the arXiv evidence.
        urls.add(f"https://huggingface.co/papers/{paper[1]}")
    return frozenset(_paper_id_for_item({"url": url}) for url in urls)


def delivered_identities(
    files: dict[str, bytes], candidates: dict[str, dict]
) -> frozenset[str]:
    """Map canonical ids to their legacy items before calling prepare_snapshot.

    An uncertain delivery may have arrived, so its event is excluded as well.
    """
    rows = [
        row
        for row in ledger(files[LEDGER])
        if row["telegram_sent"] or row.get("delivery_status") == "ambiguous_delivery"
    ]
    sent = sent_ids(files) | {
        row["top_paper_id"] for row in rows if _text(row.get("top_paper_id"))
    }
    identities = {
        key
        for key, item in candidates.items()
        if sent
        & {_paper_id_for_item(item), *legacy_item_ids(key, item.get("url") or "")}
    }
    for row in rows:
        if "canonical_event_id" in row:
            identities.add(row["canonical_event_id"])
    return frozenset(identities)


def delivered_events(files: dict[str, bytes], since: str) -> tuple[Event, ...]:
    """Return what is needed to spot copies of deliveries since a local day.

    Uncertain deliveries count, because they may have arrived. Rows archived
    without a fingerprint are left out. Their own identity still blocks them.
    """
    sent = {
        _entry_local_date(row): row["canonical_event_id"]
        for row in ledger(files[LEDGER])
        if _text(row.get("canonical_event_id"))
        and (row["telegram_sent"] or row.get("delivery_status") == "ambiguous_delivery")
    }
    return tuple(
        Event(sent[row["date"]], row["canonical_url"], read_archive_print(row[PRINT]))
        for path in sorted(files)
        if path.startswith("candidates_archive/")
        for row in _lines(files[path])
        if PRINT in row and row["date"] in sent and row["date"] >= since
    )


def _append(raw: bytes, records: list[dict]) -> bytes:
    prefix = b"\n" if raw and not raw.endswith(b"\n") else b""
    return raw + prefix + b"".join(map(_dump, records))


def _candidates(day: str, candidates: list[dict]) -> list[dict]:
    fields = {
        "id",
        "date",
        "source",
        "title",
        "canonical_url",
        "focus_area_match",
        "ranker_decision",
        "rejection_reason",
        "provenance",
    }
    seen = set()
    for row in candidates:
        if (
            set(row) - {PRINT} != fields
            or row["date"] != day
            or not _text(row["id"])
            or row["id"] in seen
            or type(row["focus_area_match"]) is not bool
            or not all(
                _text(row[k]) for k in fields - {"focus_area_match", "rejection_reason"}
            )
            or not isinstance(row["rejection_reason"], str)
            or len(_dump(row)) > 4096
        ):
            raise ValueError("Invalid or duplicate candidate metadata")
        check_url_shape(row["canonical_url"])
        if PRINT in row:
            read_archive_print(row[PRINT])
        seen.add(row["id"])
    return sorted(candidates, key=lambda row: row["id"])


def _coverage(detail: object) -> dict[str, dict[str, str]]:
    """Accept the source coverage of a quiet day. Older records have none."""
    if detail is None:
        return {}
    coverage = (
        detail.get("coverage")
        if isinstance(detail, dict) and set(detail) == {"coverage"}
        else None
    )
    if (
        not isinstance(coverage, dict)
        or not coverage
        or not all(_text(k) and _text(v) for k, v in coverage.items())
    ):
        raise ValueError("Invalid source coverage")
    return {"coverage": coverage}


def validate_day(
    audit_history: bytes,
    *,
    entry: dict,
    candidates: list[dict],
    detail: dict | None = None,
    events: tuple[DeliveryAuditEvent, ...] = (),
) -> tuple[bytes, dict[str, list[dict]]]:
    """Validate an incoming bundle independently of persisted ledger state."""
    day = entry["date"]
    local_day = date.fromisoformat(day)
    if (
        local_day.isoformat() != day
        or entry["local_date"] != day
        or datetime.fromisoformat(entry["run_at"]).utcoffset() is None
    ):
        raise ValueError("Expected a pinned local day and aware timestamp")
    if set(entry) - {
        "date",
        "local_date",
        "run_at",
        "workflow_run_id",
        "telegram_sent",
        "delivery_status",
        "top_paper_id",
        "papers_fetched",
        "abstention_reason",
        "missed_reason",
        "canonical_event_id",
        "trigger_source",
    }:
        raise ValueError("Only ledger metadata can be archived")
    ledger(_dump({"digests": [entry]}))
    if (
        not _text(entry.get("workflow_run_id"))
        or type(entry.get("papers_fetched")) is not int
        or entry["papers_fetched"] < 0
        or any(
            not isinstance(v, str) or len(v) > 512
            for k, v in entry.items()
            if k not in {"telegram_sent", "papers_fetched"}
        )
    ):
        raise ValueError("Missing run metadata")
    status = entry.get("delivery_status")
    if status not in ("delivered", "ambiguous_delivery", "skipped", "missed"):
        raise ValueError("Expected a terminal digest outcome")
    if any(event.day != local_day for event in events):
        raise ValueError("Mixed audit dates")
    audit = reconcile_delivery_audit(audit_history.decode(), list(events)).encode()
    evidence = [r for r in _lines(audit) if r["day"] == day]
    for claim in evidence:
        if claim["event_type"] != "claimed":
            continue
        outcomes = [
            r for r in evidence if r["attempt_id"] == claim["attempt_id"] and r != claim
        ]
        if not outcomes or any(
            claim.get(k) and claim[k] != r.get(k)
            for r in outcomes
            for k in ("payload_sha256", "canonical_event_id")
        ):
            raise ValueError("Unresolved or inconsistent claim")
    terminal = [
        row
        for row in evidence
        if row["event_type"]
        in {"delivered", "ambiguous_delivery", "reconciled_delivered"}
    ]
    if (status == "missed") != ("missed_reason" in entry):
        raise ValueError("Only a missed day has a missed reason")
    if status in ("skipped", "missed"):
        if terminal or entry.get("top_paper_id") or entry.get("canonical_event_id"):
            raise ValueError("Undelivered day conflicts with delivery evidence")
    elif (
        len(terminal) != 1
        or terminal[0]["event_type"] != status
        or not _text(entry.get("canonical_event_id"))
        or any(
            r["attempt_id"] == terminal[0]["attempt_id"]
            and r["event_type"] not in {"claimed", status}
            for r in evidence
        )
        or terminal[0].get("canonical_event_id") != entry["canonical_event_id"]
    ):
        raise ValueError("Missing or conflicting terminal audit")
    records = _candidates(day, candidates)
    prints = [row["id"] for row in records if PRINT in row]
    if prints and (
        status in ("skipped", "missed")
        or len(prints) > 1
        or (detail and prints != [detail.get("evidence_revision")])
    ):
        raise ValueError("Only the delivered candidate can carry a fingerprint")
    month = f"candidates_archive/{day[:7]}.jsonl"
    outcome = HISTORY if status == "delivered" else QUIET
    if status == "delivered":
        if (
            not detail
            or set(detail) - {"policy_version"}
            != {
                "brief",
                "focus_area",
                "provenance",
                "grounding_passed",
                "evidence_revision",
            }
            or set(detail["brief"]) != {*DRAFT_FIELDS, "primary_source"}
            or not all(_text(v) for v in detail["brief"].values())
            or detail["grounding_passed"] is not True
            or ("policy_version" in detail and not _text(detail["policy_version"]))
            or not _text(detail["provenance"])
            or not _text(entry.get("canonical_event_id"))
            or not re.fullmatch("[0-9a-f]{64}", detail["evidence_revision"])
        ):
            raise ValueError("Incomplete grounded brief")
        primary = detail["brief"]["primary_source"]
        check_url_shape(primary)
        if not any(
            row["id"] == detail["evidence_revision"]
            and canonicalize_url(row["canonical_url"]) == canonicalize_url(primary)
            for row in records
        ):
            raise ValueError(
                "Winning revision and source must match the archived candidate"
            )
        Domain(detail["focus_area"])
        payload = render_brief(detail["brief"])
        if sha256(payload.encode()).hexdigest() != terminal[0]["payload_sha256"]:
            raise ValueError("Brief does not match the audited Telegram payload")
        result = [
            dict(detail, date=day, canonical_event_id=entry["canonical_event_id"])
        ]
    elif status == "skipped":
        if events or not _text(entry.get("abstention_reason")):
            raise ValueError("Invalid quiet day")
        result = [
            dict(
                date=day,
                abstention_reason=entry["abstention_reason"],
                papers_fetched=entry["papers_fetched"],
                **_coverage(detail),
            )
        ]
    elif status == "missed":
        # An operational miss is not an abstention, so only the ledger has it.
        if (
            detail is not None
            or not _text(entry["missed_reason"])
            or entry.get("abstention_reason")
        ):
            raise ValueError("Invalid missed day")
        result = []
    else:
        if detail is not None:
            raise ValueError("Uncertain delivery cannot publish a brief")
        result = []
    updates = {HISTORY: [], QUIET: [], month: records}
    updates[outcome] = result
    return audit, updates


def append_day(
    files: dict[str, bytes],
    *,
    entry: dict,
    candidates: list[dict],
    detail: dict | None = None,
    events: tuple[DeliveryAuditEvent, ...] = (),
) -> dict[str, bytes]:
    """Apply a validated bundle to a nonempty persisted ledger."""
    rows = ledger(files[LEDGER])
    day = entry["date"]
    audit, updates = validate_day(
        files[AUDIT], entry=entry, candidates=candidates, detail=detail, events=events
    )
    existing = [row for row in rows if _entry_local_date(row) == day]
    for path, additions in updates.items():
        prior = [row for row in _lines(files.get(path, b"")) if row["date"] == day]
        if prior != (additions if existing else []):
            raise ValueError("Archive day conflict")
    if existing:
        if existing != [entry] or audit != files[AUDIT]:
            raise ValueError("Ledger or audit conflict")
        return files
    updated = files.copy()
    for path, additions in updates.items():
        if additions:
            updated[path] = _append(files.get(path, b""), additions)
    updated[LEDGER] = _dump(dict(json.loads(files[LEDGER]), digests=[entry, *rows]))
    updated[AUDIT] = audit
    return updated
