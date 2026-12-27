"""A run that loses the day to another attempt must never reopen it."""

import json
from datetime import datetime, time, timedelta, timezone
from unittest.mock import Mock

import pytest

from src import delivery_intent, digest_claim, fenced_delivery, kv_client
from src.collection_store import Candidate, save_collection
from src.daily_snapshot import freeze_snapshot
from src.delivery_intent import DeliveryIntent, read_delivery_intent
from src.prepared_delivery import DeliveryHistory, DeliveryStop
from src.preparation_state import acquire_preparation, publish_ready
from tests.memory_redis import FakeRedis, writes

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
DAY = NOW.date()
SOURCE = "https://example.org/paper"
PAYLOAD = "*Prepared digest*\n\n*Primary source*\n" + SOURCE
KEY = f"digest:claim:{DAY}"


@pytest.fixture
def delivery(monkeypatch):
    redis, transport = FakeRedis(), Mock(return_value=True)
    monkeypatch.setattr(kv_client, "_kv_request", redis.request)
    monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
    monkeypatch.setattr(digest_claim, "now_local", lambda: NOW)
    at = NOW - timedelta(hours=2)
    item = Candidate("event", SOURCE, at, "direct", "article evidence")
    (revision,) = save_collection("test", "source", None, at, None, [item])
    freeze_snapshot("test", at, {revision: at}, {"source": "confirmed"}, "v1")
    lease = acquire_preparation("test", DAY, at, timedelta(minutes=15))
    assert publish_ready(
        lease,
        at,
        verified_payload=PAYLOAD,
        evidence_revision=revision,
        verifier_version="v1",
    )

    def send(during_history=lambda: None):
        def history(*_):
            during_history()
            return DeliveryHistory.CLEAR

        return fenced_delivery.deliver_with_intent(
            "test",
            trusted_invocation=True,
            verifier_version="v1",
            opens_at=time(7, 30),
            closes_at=time(8),
            clock=lambda: NOW,
            read_history=history,
            transport=transport,
        )

    return redis, transport, send


@pytest.mark.parametrize("fence_lost", [False, True])
def test_lost_claim_of_a_crashed_sender_keeps_the_day_closed(delivery, fence_lost):
    """Another run sends and dies after this one has passed its first checks."""
    redis, transport, send = delivery
    started = []

    def crash_elsewhere():
        if started:
            return
        started.append(1)
        transport.side_effect = SystemExit
        with pytest.raises(SystemExit):
            send()
        transport.side_effect = None
        del redis.values[KEY]
        if fence_lost:
            (fence,) = [k for k in redis.values if k.startswith("delivery:intent:")]
            del redis.values[fence]

    assert send(crash_elsewhere) is DeliveryStop.INTENT_UNCONFIRMED
    assert redis.claim(DAY)["status"] == "ambiguous_delivery"
    send()
    transport.assert_called_once()


def test_unreadable_fence_is_not_taken_as_proof(delivery):
    redis, transport, send = delivery
    fence = writes("delivery:intent:")
    seen = []

    def fail(command):
        if fence(command):
            seen.append(1)
        return bool(seen) and "delivery:intent:" in str(command)

    redis.fail = fail
    assert send() is DeliveryStop.INTENT_UNCONFIRMED
    redis.fail = lambda _: False
    assert redis.claim(DAY)["status"] == "ambiguous_delivery"
    transport.assert_not_called()


def test_only_the_expected_unsent_fence_is_replaced(delivery):
    redis, *_ = delivery
    first, second, third = (
        DeliveryIntent(DAY, letter * 32, "f" * 64, "event") for letter in "abc"
    )
    replace = delivery_intent.replace_unsent_intent
    assert replace("test", first, second, now=NOW) is False
    delivery_intent.begin_delivery_intent("test", first, now=NOW)
    assert replace("test", third, second, now=NOW) is False
    assert read_delivery_intent("test", DAY)[0] == first
    assert replace("test", first, second, now=NOW) is True
    assert read_delivery_intent("test", DAY) == (second, None)
    for wrong in (
        dict(now=NOW + timedelta(days=1)),
        dict(now=NOW.replace(tzinfo=None)),
    ):
        with pytest.raises(ValueError):
            replace("test", second, third, **wrong)
    with pytest.raises(ValueError):
        replace("test", second, second, now=NOW)


def test_failure_that_crossed_midnight_is_never_retried(delivery):
    redis, transport, send = delivery
    redis.values[KEY] = json.dumps(
        {"owner": "x", "status": "pre_delivery_failed", "crossed_midnight": True}
    )
    assert send() is DeliveryStop.CLAIM_HELD
    transport.assert_not_called()
