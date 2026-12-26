"""Archive rows for quiet, delivered and missed days, without the morning path."""

import json
from datetime import datetime, timezone

import pytest

from src.delivery_audit import DeliveryAuditEvent
from src.digest_archive import HISTORY, LEDGER, QUIET, append_day, bootstrap
from src.prepared_brief import DRAFT_FIELDS, prepare_brief

DAY = "2026-12-15"
AT = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
URL = "https://example.org/paper"
OLD = {
    "date": "2026-12-01",
    "run_at": "2026-12-01T18:00:00+00:00",
    "telegram_sent": True,
    "top_paper_id": "old",
}
ENTRY = {
    "date": DAY,
    "local_date": DAY,
    "run_at": AT.isoformat(),
    "workflow_run_id": "101",
    "papers_fetched": 0,
    "top_paper_id": "",
    "telegram_sent": False,
}


def archive(entry, **kwargs):
    files = bootstrap(json.dumps({"digests": [OLD]}).encode())
    kwargs = {"candidates": [], **kwargs}
    updated = append_day(files, entry={**ENTRY, **entry}, **kwargs)
    # An exact replay changes nothing.
    assert append_day(updated, entry={**ENTRY, **entry}, **kwargs) == updated
    return updated


def test_quiet_row_keeps_source_coverage():
    updated = archive(
        {"delivery_status": "skipped", "abstention_reason": "empty_collection"},
        detail={"coverage": {"blog": "confirmed", "papers": "fetch_failed"}},
    )
    assert json.loads(updated[QUIET])["coverage"]["papers"] == "fetch_failed"


def test_delivered_row_keeps_the_policy_version():
    brief = {**dict.fromkeys(DRAFT_FIELDS, "Resumable"), "primary_source": URL}
    prepared = prepare_brief(
        brief,
        verified_primary_source=URL,
        evidence_revision="c" * 64,
        evidence_text="Resumable",
    )
    candidate = {
        "id": "c" * 64,
        "date": DAY,
        "source": "example.org",
        "title": "event",
        "canonical_url": URL,
        "focus_area_match": True,
        "ranker_decision": "selected",
        "rejection_reason": "",
        "provenance": "direct",
    }
    event = DeliveryAuditEvent(
        AT.date(), "a" * 32, "delivered", AT, prepared.payload_sha256, "event"
    )
    updated = archive(
        {
            "delivery_status": "delivered",
            "telegram_sent": True,
            "top_paper_id": "item",
            "canonical_event_id": "event",
            "papers_fetched": 1,
        },
        candidates=[candidate],
        events=(event,),
        detail={
            "brief": brief,
            "focus_area": "reliability",
            "provenance": "direct",
            "grounding_passed": True,
            "evidence_revision": "c" * 64,
            "policy_version": "v2",
        },
    )
    assert json.loads(updated[HISTORY])["policy_version"] == "v2"


def test_missed_day_is_a_ledger_outcome_and_not_an_abstention():
    updated = archive({"delivery_status": "missed", "missed_reason": "not_sent"})
    row = json.loads(updated[LEDGER])["digests"][0]
    assert row["delivery_status"] == "missed"
    assert not updated[QUIET] and not updated[HISTORY]


@pytest.mark.parametrize(
    "entry",
    [
        {"delivery_status": "missed"},
        {"delivery_status": "missed", "missed_reason": " "},
        {"delivery_status": "missed", "missed_reason": "x", "abstention_reason": "y"},
        {
            "delivery_status": "skipped",
            "missed_reason": "x",
            "abstention_reason": "empty",
        },
    ],
)
def test_missed_and_quiet_reasons_cannot_be_mixed(entry):
    with pytest.raises((KeyError, ValueError)):
        archive(entry)
