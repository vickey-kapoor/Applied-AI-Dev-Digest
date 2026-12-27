"""A confirmed day can be written again after the archive branch lost it."""

import json
from datetime import date
from unittest.mock import Mock

import pytest

from src import archive_batch

DAY = date(2026, 12, 15)
BATCH = {
    "entry": {
        "date": "2026-12-15",
        "local_date": "2026-12-15",
        "run_at": "2026-12-15T13:30:00+00:00",
        "workflow_run_id": "101",
        "papers_fetched": 0,
        "top_paper_id": "",
        "telegram_sent": False,
        "delivery_status": "skipped",
        "abstention_reason": "empty_collection",
    },
    "candidates": [],
    "detail": None,
    "events": (),
}


@pytest.fixture
def pending(monkeypatch):
    stored = {}

    def add(key, value):
        return stored.setdefault(key, json.dumps(value)) == json.dumps(value)

    def swap(key, raw, value, _ttl):
        assert stored[key] == raw
        stored[key] = json.dumps(value)
        return True

    monkeypatch.setattr(archive_batch, "kv_get_raw", stored.get)
    monkeypatch.setattr(archive_batch, "kv_set_if_absent", add)
    monkeypatch.setattr(archive_batch, "kv_compare_and_set", swap)
    return stored


def test_only_a_confirmed_day_is_written_again_and_its_receipt_stays(pending):
    archive = Mock()
    archive.record_day.return_value = "f" * 40

    archive_batch.republish_day("test", DAY, archive)
    archive_batch.enqueue_day("test", DAY, **BATCH)
    archive_batch.republish_day("test", DAY, archive)
    archive.record_day.assert_not_called()

    archive_batch.replay_day("test", DAY, archive)
    receipt = dict(pending)
    archive.reset_mock()
    archive.record_day.return_value = "e" * 40
    archive_batch.republish_day("test", DAY, archive)
    archive.record_day.assert_called_once_with(**BATCH)
    assert pending == receipt


def test_a_republished_day_needs_a_real_commit(pending):
    archive = Mock()
    archive.record_day.return_value = "f" * 40
    archive_batch.enqueue_day("test", DAY, **BATCH)
    archive_batch.replay_day("test", DAY, archive)
    archive.record_day.return_value = None
    with pytest.raises(ValueError, match="Missing archive commit"):
        archive_batch.republish_day("test", DAY, archive)


def test_a_batch_for_another_day_is_refused(pending):
    archive_batch.enqueue_day("test", DAY, **BATCH)
    ((key, raw),) = pending.items()
    pending.clear()
    other = date(2026, 12, 16)
    moved = archive_batch._key("test", other)
    pending[moved] = raw.replace(key, moved)
    archive = Mock()
    for publish in (archive_batch.replay_day, archive_batch.republish_day):
        with pytest.raises(ValueError):
            publish("test", other, archive)
    archive.record_day.assert_not_called()
