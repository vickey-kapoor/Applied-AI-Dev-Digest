import importlib.util
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

DAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 15, 2, tzinfo=timezone.utc)


@pytest.fixture
def journal():
    if importlib.util.find_spec("src.delivery_intent") is None:
        return None
    from src import delivery_intent

    return delivery_intent


@pytest.fixture
def redis(journal):
    records = {}

    def store(key, value, ttl_seconds=None):
        assert ttl_seconds is None
        if key in records:
            return False
        records[key] = json.dumps(value)
        return True

    def confirm(script, keys, values):
        (key,) = keys
        expected, payload = values
        if records.get(key) != expected:
            return 0
        records[key] = payload
        return 1

    if journal is None:
        yield records
        return
    with (
        patch.object(journal, "kv_set_if_absent", side_effect=store),
        patch.object(journal, "kv_get_raw", side_effect=records.get),
        patch.object(journal, "kv_eval", side_effect=confirm),
    ):
        yield records


def _intent(journal):
    return journal.DeliveryIntent(DAY, "a" * 32, "b" * 64, "event-1")


def test_crashed_transport_stays_fenced_for_every_attempt(journal, redis):
    assert journal is not None
    intent = _intent(journal)
    result = journal.IntentResult
    assert journal.read_delivery_intent("live", DAY) is None
    assert journal.begin_delivery_intent("live", intent, now=NOW) == result.CREATED
    assert journal.read_delivery_intent("live", DAY) == (intent, None)
    # Simulate death immediately after transport. No archive evidence was saved.
    assert journal.begin_delivery_intent("live", intent, now=NOW) == result.PENDING
    for different in (
        replace(intent, attempt_id="c" * 32),
        replace(intent, payload_sha256="c" * 64),
        replace(intent, canonical_event_id="event-2"),
    ):
        assert (
            journal.begin_delivery_intent("live", different, now=NOW) == result.BLOCKED
        )
    assert journal.begin_delivery_intent("shadow", intent, now=NOW) == result.CREATED
    assert all(json.loads(raw)["archive"] is None for raw in redis.values())
    with pytest.raises(ValueError, match="Chicago day"):
        journal.begin_delivery_intent("live", intent, now=NOW + timedelta(hours=4))
    with pytest.raises(ValueError, match="Chicago day"):
        journal.begin_delivery_intent("live", intent, now=NOW.replace(tzinfo=None))


def test_exact_archived_terminal_outcome_cannot_reopen_day(journal, redis):
    assert journal is not None
    intent = _intent(journal)
    proof = journal.ArchivedIntent(intent, journal.TerminalOutcome.AMBIGUOUS, "c" * 40)
    assert not journal.confirm_delivery_intent("live", proof)
    journal.begin_delivery_intent("live", intent, now=NOW)
    assert not journal.confirm_delivery_intent(
        "live", replace(proof, intent=replace(intent, canonical_event_id="different"))
    )
    with patch.object(journal, "kv_eval", return_value=0):
        assert not journal.confirm_delivery_intent("live", proof)
    with patch.object(journal, "kv_eval", return_value=None):
        with pytest.raises(ValueError, match="acknowledgement"):
            journal.confirm_delivery_intent("live", proof)
    assert journal.confirm_delivery_intent("live", proof)
    assert journal.confirm_delivery_intent("live", replace(proof, git_commit="d" * 40))
    assert journal.read_delivery_intent("live", DAY) == (intent, proof)
    archived = json.loads(next(iter(redis.values())))["archive"]
    assert archived == {"outcome": "ambiguous_delivery", "git_commit": "c" * 40}
    with pytest.raises(ValueError, match="Conflicting"):
        journal.confirm_delivery_intent(
            "live", replace(proof, outcome=journal.TerminalOutcome.DELIVERED)
        )
    assert (
        journal.begin_delivery_intent("live", intent, now=NOW)
        == journal.IntentResult.ARCHIVED
    )
    assert (
        journal.begin_delivery_intent(
            "live", replace(intent, attempt_id="c" * 32), now=NOW
        )
        == journal.IntentResult.BLOCKED
    )


def test_delivery_intent_refuses_missing_or_corrupt_redis_state(journal, redis):
    assert journal is not None
    intent = _intent(journal)
    journal.begin_delivery_intent("live", intent, now=NOW)
    (key,) = redis
    original = json.loads(redis[key])
    with patch.object(journal, "kv_get_raw", return_value=None):
        with pytest.raises(RuntimeError, match="occupied key"):
            journal.begin_delivery_intent("live", intent, now=NOW)
    for malformed in (
        "{}",
        json.dumps(dict(original, intent={})),
        json.dumps(dict(original, intent=dict(original["intent"], day="2026-01-01"))),
        json.dumps(dict(original, archive={"outcome": "delivered"})),
        json.dumps(original).replace(
            '"archive": null', '"archive": null, "archive": null'
        ),
    ):
        redis[key] = malformed
        with pytest.raises(ValueError):
            journal.begin_delivery_intent("live", intent, now=NOW)
        assert redis[key] == malformed
    with pytest.raises(ValueError, match="Invalid delivery intent"):
        replace(intent, payload_sha256="invalid")
    with pytest.raises(ValueError, match="Invalid archived"):
        journal.ArchivedIntent(intent, journal.TerminalOutcome.DELIVERED, "bad git SHA")
