import importlib.util
from datetime import datetime, time, timedelta, timezone
from unittest.mock import Mock

import pytest

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
PAYLOAD = "*Verified payload*\n"


@pytest.fixture
def orchestration(monkeypatch):
    if importlib.util.find_spec("src.prepared_delivery") is None:
        return None
    from src import prepared_delivery as delivery
    from src.delivery_preflight import PreparedDelivery
    from src.digest_claim import SendingClaim, payload_hash

    hashed = payload_hash(PAYLOAD)
    prepared = PreparedDelivery(
        NOW.date(), PAYLOAD, hashed, "https://example.org/paper", "a" * 64
    )
    claim = SendingClaim(NOW.date().isoformat(), "claim-key", "claim-owner", hashed)
    acquire = Mock(return_value=(True, claim))
    preflight = Mock(return_value=prepared)
    validate = Mock()
    mark_delivered = Mock(return_value=True)
    mark_ambiguous = Mock(return_value=True)
    release = Mock(return_value=True)
    for name, mock in [
        ("preflight_prepared_delivery", preflight),
        ("acquire_sending_claim", acquire),
        ("validate_attempt", validate),
        ("mark_delivered_today", mark_delivered),
        ("mark_ambiguous_today", mark_ambiguous),
        ("release_pre_delivery_claim", release),
    ]:
        monkeypatch.setattr(delivery, name, mock)

    transport = Mock(return_value=True)
    archive = Mock(return_value=True)
    options = {
        "trusted_invocation": True,
        "verifier_version": "v1",
        "opens_at": time(7, 30),
        "closes_at": time(8),
        "clock": Mock(return_value=NOW),
        "read_history": Mock(return_value=delivery.DeliveryHistory.CLEAR),
        "transport": transport,
        "queue_archive": archive,
    }

    def invoke(**overrides):
        return delivery.deliver_prepared("production", **(options | overrides))

    return (
        delivery,
        invoke,
        options,
        claim,
        preflight,
        acquire,
        validate,
        mark_delivered,
        mark_ambiguous,
        release,
    )


def test_prepared_delivery_transmits_exact_payload_only_after_claim(orchestration):
    assert orchestration is not None, "Prepared delivery orchestrator is missing"
    (
        delivery,
        invoke,
        options,
        claim,
        preflight,
        acquire,
        validate,
        mark_delivered,
        _,
        release,
    ) = orchestration
    result = invoke()
    assert result.outcome.status is delivery.Outcome.DELIVERED
    preflight.assert_called_once_with(
        "production", NOW.astimezone(delivery._CHICAGO), verifier_version="v1"
    )
    acquire.assert_called_once_with(
        message=PAYLOAD, expected_day=NOW.date().isoformat()
    )
    assert options["transport"].call_args.args == (PAYLOAD,)
    assert options["transport"].call_args.kwargs["claim"] == claim
    validate.assert_called_once_with(claim, PAYLOAD)
    mark_delivered.assert_called_once_with(owner=claim)
    release.assert_not_called()
    options["queue_archive"].assert_called_once_with(result.outcome)
    assert result.claim_update_confirmed and result.archive_queued


def test_prepared_delivery_refuses_invalid_policy_history_and_claim(orchestration):
    assert orchestration is not None, "Prepared delivery orchestrator is missing"
    delivery, invoke, options, claim, preflight, acquire, *_ = orchestration
    assert invoke(trusted_invocation=False) is delivery.DeliveryStop.UNTRUSTED
    with pytest.raises(ValueError, match="wall-clock"):
        invoke(opens_at=time(8), closes_at=time(8))
    assert (
        invoke(clock=lambda: NOW.replace(tzinfo=None))
        is delivery.DeliveryStop.INVALID_CLOCK
    )
    assert (
        invoke(clock=lambda: NOW + timedelta(minutes=30))
        is delivery.DeliveryStop.OUTSIDE_WINDOW
    )
    assert (
        invoke(clock=lambda: NOW - timedelta(seconds=1))
        is delivery.DeliveryStop.OUTSIDE_WINDOW
    )
    assert (
        invoke(read_history=lambda day: delivery.DeliveryHistory.TERMINAL)
        is delivery.DeliveryStop.HISTORY_BLOCKED
    )
    assert (
        invoke(read_history=lambda day: delivery.DeliveryHistory.UNRESOLVED)
        is delivery.DeliveryStop.HISTORY_BLOCKED
    )
    assert (
        invoke(read_history=Mock(side_effect=OSError))
        is delivery.DeliveryStop.HISTORY_UNAVAILABLE
    )
    acquire.assert_not_called()
    prepared = preflight.return_value
    preflight.return_value = delivery.DeliveryRefusal.INVALID_PAYLOAD
    assert invoke() is delivery.DeliveryRefusal.INVALID_PAYLOAD
    acquire.assert_not_called()
    preflight.return_value = prepared
    acquire.return_value = False, claim
    assert invoke() is delivery.DeliveryStop.CLAIM_HELD
    acquire.side_effect = OSError
    assert invoke() is delivery.DeliveryStop.CLAIM_UNAVAILABLE
    options["transport"].assert_not_called()


def test_ambiguous_and_unconfirmed_delivery_stay_locked(orchestration):
    assert orchestration is not None, "Prepared delivery orchestrator is missing"
    (
        delivery,
        invoke,
        options,
        claim,
        _,
        _,
        _,
        mark_delivered,
        mark_ambiguous,
        release,
    ) = orchestration
    mark_ambiguous.return_value = False
    transport = options["transport"]
    transport.side_effect = TimeoutError
    result = invoke()
    assert result.outcome.status is delivery.Outcome.AMBIGUOUS
    assert not result.claim_update_confirmed
    transport.assert_called_once()
    mark_ambiguous.assert_called_once_with("transport_unconfirmed", owner=claim)
    options["queue_archive"].assert_called_once_with(result.outcome)
    release.assert_not_called()

    transport.side_effect = None
    transport.return_value = False
    assert invoke().outcome.status is delivery.Outcome.AMBIGUOUS

    transport.return_value = True
    mark_delivered.side_effect = OSError
    options["queue_archive"].side_effect = OSError
    result = invoke()
    assert result.outcome.status is delivery.Outcome.DELIVERED
    assert not result.claim_update_confirmed and not result.archive_queued
    release.assert_not_called()


def test_window_guard_and_non_delivery_archive_order(orchestration):
    assert orchestration is not None, "Prepared delivery orchestrator is missing"
    delivery, invoke, options, claim, _, _, validate, _, _, release = orchestration
    closed = NOW + timedelta(minutes=30)
    clock = Mock(side_effect=[NOW, NOW, closed])
    events = []

    def safe_transport(payload, *, claim, before_attempt):
        # The injected transport reached a retry without starting a request.
        before_attempt()
        pytest.fail("Transmission passed a closed window")

    def archive(outcome):
        assert outcome.status is delivery.Outcome.PROVEN_NON_DELIVERY
        events.append("archive")
        return True

    def release_claim(*args, **kwargs):
        events.append("release")
        return True

    release.side_effect = release_claim
    result = invoke(clock=clock, transport=safe_transport, queue_archive=archive)
    assert validate.call_count == 2
    assert result.claim_update_confirmed
    assert events == ["archive", "release"]
    release.assert_called_once_with("proven_non_delivery", owner=claim)

    release.reset_mock()
    options["transport"].side_effect = delivery.PreDeliveryError
    result = invoke(queue_archive=lambda outcome: False)
    assert result.outcome.status is delivery.Outcome.PROVEN_NON_DELIVERY
    assert not result.archive_queued and not result.claim_update_confirmed
    release.assert_not_called()


def test_terminal_history_is_rechecked_on_owned_attempt(orchestration):
    assert orchestration is not None, "Prepared delivery orchestrator is missing"
    delivery, invoke, options, _, _, _, validate, _, _, release = orchestration
    for latest in (delivery.DeliveryHistory.TERMINAL, OSError("offline")):
        history = Mock(side_effect=[delivery.DeliveryHistory.CLEAR, latest])
        outcome = invoke(read_history=history)
        assert outcome.outcome.status is delivery.Outcome.PROVEN_NON_DELIVERY
        assert outcome.claim_update_confirmed and outcome.archive_queued
    validate.assert_not_called()
    options["transport"].assert_not_called()
    assert release.call_count == 2
