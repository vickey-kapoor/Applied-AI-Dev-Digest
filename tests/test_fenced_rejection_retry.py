"""Fenced delivery retries once after proven non-delivery, and never otherwise."""

from datetime import datetime, time, timedelta, timezone
from functools import partial
from unittest.mock import Mock

import pytest
import requests

from src import digest_claim, kv_client, telegram_sender
from src.collection_store import Candidate, save_collection
from src.daily_snapshot import freeze_snapshot
from src.fenced_delivery import deliver_with_intent
from src.preparation_state import acquire_preparation, publish_ready
from src.prepared_delivery import DeliveryHistory, DeliveryStop, Outcome
from tests.memory_redis import FakeRedis

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
SOURCE = "https://example.org/paper"
PAYLOAD = "*Prepared digest*\n\n*Primary source*\n" + SOURCE
REJECTED = {"ok": False, "error_code": 400, "description": "Bad Request"}


def reply(status, body):
    response = Mock(status_code=status)
    response.json.return_value = body
    return response


ACCEPTED = reply(200, {"ok": True, "result": {"message_id": 1}})


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setattr(kv_client, "_kv_request", FakeRedis().request)
    monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
    monkeypatch.setattr(digest_claim, "now_local", lambda: NOW)
    monkeypatch.setattr("src.utils.retry.time.sleep", lambda _: None)
    at = NOW - timedelta(hours=2)
    item = Candidate("event", SOURCE, at, "direct", "article evidence")
    (revision,) = save_collection("test", "source", None, at, None, [item])
    freeze_snapshot("test", at, {revision: at}, {"source": "confirmed"}, "v1")
    lease = acquire_preparation("test", NOW.date(), at, timedelta(minutes=15))
    assert publish_ready(
        lease,
        at,
        verified_payload=PAYLOAD,
        evidence_revision=revision,
        verifier_version="v1",
    )

    def run(*answers):
        """Offer the given Telegram answers. Return the result and request count."""
        post = Mock(side_effect=answers)
        monkeypatch.setattr(telegram_sender.requests, "post", post)
        result = deliver_with_intent(
            "test",
            trusted_invocation=True,
            verifier_version="v1",
            opens_at=time(7, 30),
            closes_at=time(8),
            clock=lambda: NOW,
            read_history=lambda *_: DeliveryHistory.CLEAR,
            transport=partial(telegram_sender.send_telegram_message, "token", "chat"),
        )
        return result, post.call_count

    return run


def test_backup_sends_after_a_definite_rejection(send):
    first, _ = send(reply(400, REJECTED))
    assert first.outcome.status is Outcome.PROVEN_NON_DELIVERY
    second, requests_made = send(ACCEPTED)
    assert requests_made == 1
    assert second.outcome.status is Outcome.DELIVERED
    assert send(ACCEPTED) == (DeliveryStop.HISTORY_BLOCKED, 0)


def test_second_rejection_exhausts_the_limit(send):
    send(reply(400, REJECTED))
    send(reply(400, REJECTED))
    assert send(ACCEPTED) == (DeliveryStop.HISTORY_BLOCKED, 0)


@pytest.mark.parametrize(
    "answer",
    [
        requests.ReadTimeout("late"),
        requests.ConnectionError("reset"),
        reply(302, {}),
        reply(500, {"ok": False, "error_code": 500}),
        reply(400, {"ok": True, "result": {"message_id": 1}}),
        reply(200, ["malformed"]),
    ],
)
def test_uncertain_answer_never_allows_another_request(send, answer):
    first, _ = send(answer)
    assert first.outcome.status is Outcome.AMBIGUOUS
    assert send(ACCEPTED) == (DeliveryStop.HISTORY_BLOCKED, 0)
