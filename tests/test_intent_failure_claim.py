"""A failed pre-send intent write must not hold the claim as a possible send."""

from datetime import datetime, time, timedelta, timezone
from unittest.mock import Mock

import pytest

from src import digest_claim, fenced_delivery, kv_client, telegram_sender
from src.collection_store import Candidate, save_collection
from src.daily_snapshot import freeze_snapshot
from src.prepared_delivery import DeliveryHistory, DeliveryStop, Outcome
from src.preparation_state import acquire_preparation, publish_ready
from tests.memory_redis import FakeRedis, writes

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
SOURCE = "https://example.org/paper"
PAYLOAD = "*Prepared digest*\n\n*Primary source*\n" + SOURCE


@pytest.fixture
def delivery(monkeypatch):
    redis, clock = FakeRedis(), {"now": NOW}
    monkeypatch.setattr(kv_client, "_kv_request", redis.request)
    monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
    monkeypatch.setattr(digest_claim, "now_local", lambda: clock["now"])
    monkeypatch.setattr("src.utils.retry.time.sleep", lambda _: None)
    accepted = Mock(status_code=200)
    accepted.json.return_value = {"ok": True, "result": {"message_id": 1}}
    post = Mock(return_value=accepted)
    monkeypatch.setattr(telegram_sender.requests, "post", post)

    def prepare(now):
        at = now - timedelta(hours=2)
        item = Candidate("event", SOURCE, at, "direct", "article evidence")
        revision = save_collection("test", str(now.date()), None, at, None, [item])[0]
        freeze_snapshot("test", at, {revision: at}, {"source": "confirmed"}, "v1")
        lease = acquire_preparation("test", now.date(), at, timedelta(minutes=15))
        assert publish_ready(
            lease,
            at,
            verified_payload=PAYLOAD,
            evidence_revision=revision,
            verifier_version="v1",
        )

    def send():
        return fenced_delivery.deliver_with_intent(
            "test",
            trusted_invocation=True,
            verifier_version="v1",
            opens_at=time(7, 30),
            closes_at=time(8),
            clock=lambda: clock["now"],
            read_history=lambda *_: DeliveryHistory.CLEAR,
            transport=lambda payload, **kw: telegram_sender.send_telegram_message(
                "token", "chat", payload, **kw
            ),
        )

    prepare(NOW)
    return redis, clock, post, prepare, send


def test_unwritten_intent_allows_a_retry_the_same_day(delivery):
    redis, _, post, _, send = delivery
    redis.fail = writes("delivery:intent:")
    assert send() is DeliveryStop.INTENT_UNCONFIRMED
    post.assert_not_called()
    assert redis.claim(NOW.date())["status"] == "pre_delivery_failed"

    redis.fail = lambda _: False
    # Other senders do not inherit the retry.
    assert digest_claim.can_send_today() is False
    assert digest_claim.acquire_sending_claim(message="x")[0] is False
    assert send().outcome.status is Outcome.DELIVERED
    post.assert_called_once()
    assert redis.claim(NOW.date())["status"] == "delivered"
    assert send() is DeliveryStop.HISTORY_BLOCKED
    post.assert_called_once()


def test_partly_written_intent_blocks_only_its_own_day(delivery):
    redis, clock, post, prepare, send = delivery
    redis.fail = writes("archive:reconcile:")
    assert send() is DeliveryStop.INTENT_UNCONFIRMED
    redis.fail = lambda _: False
    # The fence exists, so the same day stays closed.
    assert send() is DeliveryStop.HISTORY_BLOCKED
    post.assert_not_called()

    clock["now"] = NOW + timedelta(days=1)
    prepare(clock["now"])
    result = send()
    assert result is not DeliveryStop.CLAIM_HELD
    assert result.outcome.status is Outcome.DELIVERED
    post.assert_called_once()


def test_uncertain_send_still_blocks_both_days(delivery):
    """Supported control: possible transmissions keep every existing lock."""
    redis, clock, post, prepare, send = delivery
    post.side_effect = SystemExit  # The runner dies during the request.
    with pytest.raises(SystemExit):
        send()
    assert redis.claim(NOW.date())["status"] == "sending"
    assert digest_claim.can_send_today() is False
    clock["now"] = NOW + timedelta(days=1)
    prepare(clock["now"])
    assert send() is DeliveryStop.CLAIM_HELD
    post.assert_called_once()


@pytest.mark.parametrize(
    "status", ["sending", "claimed", "delivered", "ambiguous_delivery"]
)
def test_other_owners_and_statuses_are_never_replaced(delivery, status):
    redis, *_ = delivery
    key = f"digest:claim:{NOW.date()}"
    raw = f'{{"owner": "other", "status": "{status}"}}'
    redis.values[key] = raw
    assert digest_claim.acquire_sending_claim(message="x")[0] is False
    assert redis.values[key] == raw
