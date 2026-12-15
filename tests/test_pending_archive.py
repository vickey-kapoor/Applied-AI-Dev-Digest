import importlib.util
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src.delivery_audit import DeliveryAuditEvent

DAY = date(2026, 12, 15)
EVENT = DeliveryAuditEvent(
    DAY, "e" * 32, "claimed", datetime(2026, 12, 15, 13, tzinfo=timezone.utc)
)
DELIVERED = replace(EVENT, event_type="delivered")


@pytest.fixture
def pending_archive():
    # The measured base has the audit event schema but no Redis bookkeeping.
    if importlib.util.find_spec("src.pending_archive") is None:
        return None
    from src import pending_archive

    return pending_archive


@pytest.fixture
def redis(pending_archive):
    records = {}
    ttls = {}

    def insert(key, value, ttl=None):
        if key in records:
            return False
        records[key] = json.dumps(value)
        ttls[key] = ttl
        return True

    def compare(script, keys, args):
        (key,) = keys
        before, after, seconds = args
        if records.get(key) != before:
            return 0
        records[key] = after
        ttls[key] = int(seconds) or None
        return 1

    if pending_archive is None:
        yield records, ttls
        return
    with (
        patch.object(pending_archive, "kv_get_raw", side_effect=records.get),
        patch.object(pending_archive, "kv_set_if_absent", side_effect=insert),
        patch.object(pending_archive, "kv_eval", side_effect=compare),
    ):
        yield records, ttls


def test_only_exact_pending_event_is_confirmed(pending_archive, redis):
    assert pending_archive is not None
    archive = pending_archive
    records, ttls = redis
    assert not archive.confirm_archived_event("shadow", EVENT, "a" * 40)
    archive.enqueue_archive_event("shadow", EVENT)
    archive.enqueue_archive_event("shadow", EVENT)
    assert archive.pending_archive_events("shadow", DAY) == [EVENT]
    assert archive.pending_archive_events("prod", DAY) == []
    (key,) = records
    assert ttls[key] is None
    archive.enqueue_archive_event("shadow", DELIVERED)
    conflicting = replace(EVENT, occurred_at=EVENT.occurred_at + timedelta(seconds=1))
    with pytest.raises(ValueError, match="Conflicting"):
        archive.confirm_archived_event("shadow", conflicting, "a" * 40)
    with pytest.raises(ValueError, match="commit SHA"):
        archive.confirm_archived_event("shadow", EVENT, "not a SHA")
    assert archive.confirm_archived_event("shadow", EVENT, "a" * 40)
    assert ttls[key] is None
    assert archive.pending_archive_events("shadow", DAY) == [DELIVERED]
    assert archive.confirm_archived_event("shadow", DELIVERED, "b" * 40)
    assert archive.pending_archive_events("shadow", DAY) == []
    assert ttls[key] == archive.CONFIRMED_TTL_SECONDS
    assert archive.confirm_archived_event("shadow", EVENT, "b" * 40)
    assert {entry["commit"] for entry in json.loads(records[key]).values()} == {
        "a" * 40,
        "b" * 40,
    }

    follow_up = replace(EVENT, event_type="reconciled_delivered")
    archive.enqueue_archive_event("shadow", follow_up)
    assert ttls[key] is None
    assert archive.pending_archive_events("shadow", DAY) == [follow_up]


def test_archive_retries_redis_conflict_and_checks_ack(pending_archive, redis):
    assert pending_archive is not None
    archive = pending_archive
    archive.enqueue_archive_event("shadow", EVENT)
    normal_eval = archive.kv_eval.side_effect
    with patch.object(archive, "kv_eval", side_effect=[0, 0, 0, 0]):
        with pytest.raises(RuntimeError, match="concurrently"):
            archive.confirm_archived_event("shadow", EVENT, "a" * 40)
    with patch.object(archive, "kv_eval", return_value=None):
        with pytest.raises(ValueError, match="acknowledgement"):
            archive.enqueue_archive_event("shadow", DELIVERED)
    replies = iter([False, True])

    def conflict_once(*args):
        return normal_eval(*args) if next(replies) else 0

    with patch.object(archive, "kv_eval", side_effect=conflict_once):
        archive.enqueue_archive_event("shadow", DELIVERED)
    assert archive.pending_archive_events("shadow", DAY) == [EVENT, DELIVERED]
    with patch.object(archive, "kv_eval", return_value=0):
        with pytest.raises(RuntimeError, match="concurrently"):
            archive.enqueue_archive_event(
                "shadow", replace(EVENT, event_type="ambiguous_delivery")
            )


def test_archive_checks_redis_state_before_updates(pending_archive, redis):
    assert pending_archive is not None
    archive = pending_archive
    records, _ = redis
    archive.enqueue_archive_event("shadow", EVENT)
    (key,) = records
    content = json.loads(records[key])
    (event_id,) = content
    entry = content[event_id]
    for malformed in (
        "[]",
        json.dumps({"wrong": entry}),
        json.dumps({event_id: None}),
        json.dumps({event_id: dict(entry, commit="wrong")}),
    ):
        records[key] = malformed
        with pytest.raises(ValueError, match="Invalid archive reconciliation"):
            archive.enqueue_archive_event("shadow", DELIVERED)
        assert records[key] == malformed
