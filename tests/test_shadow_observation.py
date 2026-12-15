import importlib.util
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

CHICAGO = ZoneInfo("America/Chicago")
EXPECTED = datetime(2026, 12, 15, 7, 30, tzinfo=CHICAGO)
NAMESPACE = "shadow-test"


@pytest.fixture
def api():
    if importlib.util.find_spec("src.shadow_observation") is None:
        return None, None
    from src import delivery_preflight, shadow_observation

    return shadow_observation, delivery_preflight


def test_shadow_observes_current_preparation_and_shares_only_eligibility(
    api, monkeypatch
):
    observation, preflight = api
    assert observation is not None, "Shadow observation stage has not been implemented"
    from src import (
        article_fetcher,
        digest_claim,
        kv_client,
        openai_call,
        telegram_sender,
    )

    def forbid(*args, **kwargs):
        pytest.fail("An observation attempted a network, model, or claim operation")

    monkeypatch.setattr(kv_client, "_kv_request", forbid)
    monkeypatch.setattr(digest_claim, "acquire_sending_claim", forbid)
    monkeypatch.setattr(telegram_sender, "send_telegram_message", forbid)
    monkeypatch.setattr(openai_call, "call_json", forbid)
    monkeypatch.setattr(article_fetcher, "fetch_article_with_provenance", forbid)

    from src.digest_claim import payload_hash

    source = "https://example.org/paper"
    revision = "a" * 64
    payload = "Confidential test content\n\n*Primary source*\n" + source
    reads = Mock(
        return_value={
            "day": EXPECTED.date().isoformat(),
            "status": "ready",
            "verifier_version": "v1",
            "snapshot_id": "frozen",
            "evidence_revision": revision,
            "payload": payload,
            "payload_sha256": payload_hash(payload),
        }
    )
    monkeypatch.setattr(preflight, "read_preparation", reads)
    monkeypatch.setattr(
        preflight,
        "read_snapshot",
        lambda *_: {"id": "frozen", "inputs": {"revisions": [revision]}},
    )
    monkeypatch.setattr(
        preflight,
        "read_revision",
        lambda *_: {"source_url": source, "evidence": "Private test evidence"},
    )
    observed = (EXPECTED + timedelta(minutes=3)).astimezone(timezone.utc)
    actual = observation.observe_shadow_delivery(
        NAMESPACE,
        EXPECTED,
        verifier_version="v1",
        clock=lambda: observed,
        preflight=preflight.preflight_prepared_delivery,
    )
    reads.assert_called_once_with(NAMESPACE, EXPECTED.date())
    assert asdict(actual) == {
        "expected_at": "2026-12-15T07:30:00-06:00",
        "observed_at": "2026-12-15T07:33:00-06:00",
        "status": "eligible",
        "reason": None,
    }


def test_shadow_timing_and_namespace_refuse_before_reading(api):
    observation, _ = api
    assert observation is not None, "Shadow observation stage has not been implemented"
    read_only = Mock()
    options = {"verifier_version": "v1", "preflight": read_only}
    for current, reason in [
        (EXPECTED - timedelta(seconds=1), "before_slot"),
        (EXPECTED + timedelta(days=1), "wrong_day"),
        (EXPECTED - timedelta(days=1), "wrong_day"),
    ]:
        result = observation.observe_shadow_delivery(
            NAMESPACE, EXPECTED, clock=lambda: current, **options
        )
        assert result.status == "refused" and result.reason == reason
    with pytest.raises(ValueError, match="shadow namespace"):
        observation.observe_shadow_delivery(
            "production", EXPECTED, clock=lambda: EXPECTED, **options
        )
    with pytest.raises(ValueError, match="timezone"):
        observation.observe_shadow_delivery(
            NAMESPACE, EXPECTED.replace(tzinfo=None), clock=lambda: EXPECTED, **options
        )
    with pytest.raises(ValueError, match="valid Chicago wall time"):
        observation.observe_shadow_delivery(
            NAMESPACE,
            datetime(2026, 3, 8, 2, 30, tzinfo=CHICAGO),
            clock=lambda: EXPECTED,
            **options,
        )
    with pytest.raises(ValueError, match="verifier version"):
        observation.observe_shadow_delivery(
            NAMESPACE,
            EXPECTED,
            verifier_version=" ",
            clock=lambda: EXPECTED,
            preflight=read_only,
        )
    read_only.assert_not_called()


def test_shadow_uses_absolute_time_during_repeated_chicago_hour(api):
    observation, _ = api
    assert observation is not None, "Shadow observation stage has not been implemented"
    later_occurrence = datetime(2026, 11, 1, 1, 20, tzinfo=CHICAGO, fold=1)
    earlier_occurrence = datetime(2026, 11, 1, 1, 50, tzinfo=CHICAGO)
    read_only = Mock()
    result = observation.observe_shadow_delivery(
        NAMESPACE,
        later_occurrence,
        verifier_version="v1",
        clock=lambda: earlier_occurrence,
        preflight=read_only,
    )
    assert result.reason == "before_slot"
    assert result.expected_at.endswith("-06:00")
    assert result.observed_at.endswith("-05:00")
    read_only.assert_not_called()


def test_shadow_refuses_typed_and_unknown_failures_with_redacted_details(api):
    observation, preflight = api
    assert observation is not None, "Shadow observation stage has not been implemented"
    cases = [
        (
            Mock(return_value=preflight.DeliveryRefusal.INVALID_EVIDENCE),
            "invalid_evidence",
        ),
        (
            Mock(return_value=preflight.DeliveryRefusal.STORAGE_UNAVAILABLE),
            "storage_unavailable",
        ),
        (Mock(side_effect=OSError("confidential details")), "preflight_unavailable"),
        (Mock(return_value=None), "invalid_result"),
        (
            Mock(
                return_value=preflight.PreparedDelivery(
                    (EXPECTED - timedelta(days=1)).date(),
                    "payload",
                    "digest",
                    "link",
                    "id",
                )
            ),
            "invalid_result",
        ),
    ]
    for reader, reason in cases:
        result = observation.observe_shadow_delivery(
            NAMESPACE,
            EXPECTED,
            verifier_version="v1",
            clock=lambda: EXPECTED,
            preflight=reader,
        )
        assert result.status == "refused"
        assert result.reason == reason
        assert "confidential" not in repr(result)
