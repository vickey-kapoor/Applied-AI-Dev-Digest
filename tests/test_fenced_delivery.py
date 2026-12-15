import importlib.util
import json
from datetime import datetime, time, timedelta, timezone
from functools import partial
from unittest.mock import Mock

import pytest
import requests

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
NAMESPACE = "test-isolated"
EVENT_ID = "canonical-paper"
SOURCE = "https://example.org/paper"
PAYLOAD = "*Prepared digest*\n\n*Primary source*\n" + SOURCE


@pytest.fixture
def setup_delivery(monkeypatch):
    if importlib.util.find_spec("src.fenced_delivery") is None:
        return None

    from src import (
        digest_claim,
        fenced_delivery,
        kv_client,
        pending_archive,
        telegram_sender,
    )
    from src.collection_store import Candidate, save_collection
    from src.daily_snapshot import freeze_snapshot
    from src.delivery_intent import read_delivery_intent
    from src.preparation_state import acquire_preparation, publish_ready

    records = {}

    def redis_request(method, path, command):
        assert (method, path) == ("POST", "/")
        if command[0] == "GET":
            return {"result": records.get(command[1])}
        if command[0] == "SET":
            _, key, value, *options = command
            assert "NX" in options
            if key in records:
                return {"result": None}
            records[key] = value
            return {"result": "OK"}
        script, _, key, expected, *update = command[1:]
        assert command[0] == "EVAL"
        if script == pending_archive._REPLACE:
            if records.get(key) != expected:
                return {"result": 0}
            records[key] = update[0]
            return {"result": 1}
        if records.get(key) != expected:
            return {"result": None}
        if script == kv_client._LUA_COMPARE_AND_SET:
            records[key] = update[0]
            return {"result": "OK"}
        assert script == kv_client._LUA_COMPARE_AND_DELETE
        del records[key]
        return {"result": 1}

    monkeypatch.setattr(kv_client, "_kv_request", redis_request)
    monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
    monkeypatch.setattr(digest_claim, "now_local", lambda: NOW)
    monkeypatch.setattr("src.utils.retry.time.sleep", lambda _: None)
    snapshot_cutoff = NOW - timedelta(hours=2)
    revision = save_collection(
        NAMESPACE,
        "source",
        None,
        snapshot_cutoff,
        None,
        [Candidate(EVENT_ID, SOURCE, snapshot_cutoff, "direct", "article evidence")],
    )[0]
    freeze_snapshot(
        NAMESPACE,
        snapshot_cutoff,
        {revision: snapshot_cutoff},
        {"source": "confirmed"},
        "v1",
    )
    lease = acquire_preparation(
        NAMESPACE, NOW.date(), snapshot_cutoff, timedelta(minutes=15)
    )
    assert publish_ready(
        lease,
        snapshot_cutoff,
        verified_payload=PAYLOAD,
        evidence_revision=revision,
        verifier_version="v1",
    )
    accepted = Mock(status_code=200)
    accepted.json.return_value = {"ok": True, "result": {"message_id": 1}}
    post = Mock(return_value=accepted)
    monkeypatch.setattr(telegram_sender.requests, "post", post)

    def send(**overrides):
        return fenced_delivery.deliver_with_intent(
            NAMESPACE,
            **(
                {
                    "trusted_invocation": True,
                    "verifier_version": "v1",
                    "opens_at": time(7, 30),
                    "closes_at": time(8),
                    "clock": lambda: NOW,
                    "read_history": lambda day,
                    own_intent: fenced_delivery.DeliveryHistory.CLEAR,
                    "transport": partial(
                        telegram_sender.send_telegram_message, "test-token", "test-chat"
                    ),
                }
                | overrides
            ),
        )

    return (
        fenced_delivery,
        digest_claim,
        read_delivery_intent,
        records,
        post,
        accepted,
        send,
    )


def test_fenced_delivery_records_exact_claim_before_first_request(setup_delivery):
    assert setup_delivery is not None, "Fenced delivery integration is missing"
    from src.delivery_audit import reconcile_delivery_audit
    from src.pending_archive import pending_archive_events

    delivery, claim, read_intent, records, post, accepted, send = setup_delivery
    claimed_events = []

    def request(*args, **kwargs):
        assert kwargs["json"]["text"] == PAYLOAD
        intent, archive = read_intent(NAMESPACE, NOW.date())
        assert archive is None
        events = pending_archive_events(NAMESPACE, NOW.date())
        assert len(events) == 1 and events[0].event_type == "claimed"
        assert events[0].attempt_id == intent.attempt_id
        assert events[0].canonical_event_id == intent.canonical_event_id == EVENT_ID
        assert (
            events[0].payload_sha256
            == intent.payload_sha256
            == claim.payload_hash(PAYLOAD)
        )
        claimed_events.append(intent)
        return accepted

    post.side_effect = request
    history = Mock(return_value=delivery.DeliveryHistory.CLEAR)
    result = send(read_history=history)
    assert result.outcome.status is delivery.Outcome.DELIVERED
    assert result.archive_queued and result.claim_update_confirmed
    assert result.outcome.attempt_id == claimed_events[0].attempt_id
    assert history.call_args_list[0].args == (NOW.date(), None)
    assert history.call_args_list[-1].args == (NOW.date(), claimed_events[0])
    events = pending_archive_events(NAMESPACE, NOW.date())
    lines = [
        json.loads(line) for line in reconcile_delivery_audit("", events).splitlines()
    ]
    assert [row["event_type"] for row in lines] == ["claimed", "delivered"]
    assert all(row["canonical_event_id"] == EVENT_ID for row in lines)
    assert all(
        row["payload_sha256"] == claimed_events[0].payload_sha256 for row in lines
    )

    del records[claim.claim_key(NOW.date().isoformat())]
    assert send() is delivery.DeliveryStop.HISTORY_BLOCKED
    post.assert_called_once()


def test_unknown_or_conflicting_intent_never_reaches_transport(
    setup_delivery, monkeypatch
):
    assert setup_delivery is not None, "Fenced delivery integration is missing"
    delivery, claim, read_intent, records, post, _, send = setup_delivery
    begin = delivery.begin_delivery_intent
    monkeypatch.setattr(
        delivery,
        "begin_delivery_intent",
        Mock(return_value=delivery.IntentResult.BLOCKED),
    )
    assert send() is delivery.DeliveryStop.INTENT_UNCONFIRMED
    post.assert_not_called()
    del records[claim.claim_key(NOW.date().isoformat())]

    def lost_ack(*args, **kwargs):
        assert begin(*args, **kwargs) is delivery.IntentResult.CREATED
        raise OSError("Lost Redis acknowledgement")

    monkeypatch.setattr(delivery, "begin_delivery_intent", lost_ack)
    assert send() is delivery.DeliveryStop.INTENT_UNCONFIRMED
    assert read_intent(NAMESPACE, NOW.date()) is not None
    assert send() is delivery.DeliveryStop.HISTORY_BLOCKED
    post.assert_not_called()


def test_missing_canonical_identity_or_failed_intent_queue_prevents_send(
    setup_delivery, monkeypatch
):
    assert setup_delivery is not None, "Fenced delivery integration is missing"
    delivery, claim, read_intent, records, post, _, send = setup_delivery
    read_revision = delivery.read_revision
    monkeypatch.setattr(delivery, "read_revision", lambda *args: {"canonical_id": " "})
    assert send() is delivery.DeliveryStop.INTENT_UNCONFIRMED
    assert read_intent(NAMESPACE, NOW.date()) is None
    del records[claim.claim_key(NOW.date().isoformat())]

    monkeypatch.setattr(delivery, "read_revision", read_revision)
    monkeypatch.setattr(delivery, "enqueue_archive_event", Mock(side_effect=OSError))
    assert send() is delivery.DeliveryStop.INTENT_UNCONFIRMED
    assert read_intent(NAMESPACE, NOW.date()) is not None
    assert claim.claim_key(NOW.date().isoformat()) in records
    post.assert_not_called()


def test_missing_intent_during_proven_connect_retry_does_not_release_claim(
    setup_delivery,
):
    assert setup_delivery is not None, "Fenced delivery integration is missing"
    delivery, claim, _, records, post, _, send = setup_delivery

    def lose_fence(*args, **kwargs):
        key = next(key for key in records if key.startswith("delivery:intent:"))
        del records[key]
        raise requests.ConnectTimeout("connect timed out")

    post.side_effect = lose_fence
    result = send()
    assert result.outcome.status is delivery.Outcome.PROVEN_NON_DELIVERY
    assert not result.archive_queued and not result.claim_update_confirmed
    assert claim.claim_key(NOW.date().isoformat()) in records
    post.assert_called_once()


def test_unacknowledged_terminal_queue_preserves_claim_after_acceptance(
    setup_delivery, monkeypatch
):
    assert setup_delivery is not None, "Fenced delivery integration is missing"
    delivery, claim, read_intent, records, post, _, send = setup_delivery
    enqueue = delivery.enqueue_archive_event

    def queue(namespace, event):
        if event.event_type == "delivered":
            raise OSError("Archive enqueue acknowledgement missing")
        enqueue(namespace, event)

    monkeypatch.setattr(delivery, "enqueue_archive_event", queue)
    result = send()
    assert result.outcome.status is delivery.Outcome.DELIVERED
    assert result.claim_update_confirmed and not result.archive_queued
    assert read_intent(NAMESPACE, NOW.date()) is not None
    assert claim.claim_key(NOW.date().isoformat()) in records
    post.assert_called_once()


def test_enriched_audit_rejects_partial_intent_and_conflicting_outcome(setup_delivery):
    assert setup_delivery is not None, "Fenced delivery integration is missing"
    from src.delivery_audit import DeliveryAuditEvent, reconcile_delivery_audit

    with pytest.raises(ValueError, match="metadata"):
        reconcile_delivery_audit(
            "", [DeliveryAuditEvent(NOW.date(), "1" * 32, "claimed", NOW, "a" * 64)]
        )
    good = DeliveryAuditEvent(
        NOW.date(), "1" * 32, "delivered", NOW, "a" * 64, EVENT_ID
    )
    bad = DeliveryAuditEvent(NOW.date(), "1" * 32, "delivered", NOW, "b" * 64, EVENT_ID)
    archived = reconcile_delivery_audit("", [good])
    with pytest.raises(ValueError, match="Conflicting"):
        reconcile_delivery_audit(archived, [bad])
