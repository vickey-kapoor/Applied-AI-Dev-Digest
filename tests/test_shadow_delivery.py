from dataclasses import asdict
from datetime import date, datetime, timezone

import pytest

NOW = datetime(2026, 12, 15, 5, 50, tzinfo=timezone.utc)
DAY = date(2026, 12, 14)
PRIMARY_SOURCE = "https://example.org/project"
REVISION = "a" * 64


@pytest.fixture
def fixture_inputs(monkeypatch):
    from src import delivery_preflight as delivery

    def unexpected_io(*args, **kwargs):
        pytest.fail("Shadow delivery attempted to call live storage or transport")

    for name in ("read_preparation", "read_snapshot", "read_revision"):
        monkeypatch.setattr(delivery, name, unexpected_io)

    from src import (
        article_fetcher,
        digest_claim,
        kv_client,
        openai_call,
        telegram_sender,
    )

    monkeypatch.setattr(kv_client, "_kv_request", unexpected_io)
    monkeypatch.setattr(digest_claim, "acquire_sending_claim", unexpected_io)
    monkeypatch.setattr(telegram_sender, "send_telegram_message", unexpected_io)
    monkeypatch.setattr(openai_call, "call_json", unexpected_io)
    monkeypatch.setattr(article_fetcher, "fetch_article_with_provenance", unexpected_io)

    payload = "Exact prepared payload\n\n*Primary source*\n" + PRIMARY_SOURCE
    state = {
        "day": DAY.isoformat(),
        "status": "ready",
        "verifier_version": "v1",
        "snapshot_id": "frozen",
        "evidence_revision": REVISION,
        "payload": payload,
        "payload_sha256": delivery.payload_hash(payload),
    }
    return delivery, {
        "verifier_version": "v1",
        "preparations": {DAY: state},
        "snapshots": {DAY: {"id": "frozen", "inputs": {"revisions": [REVISION]}}},
        "revisions": {
            REVISION: {"source_url": PRIMARY_SOURCE, "evidence": "Source text"}
        },
    }


def test_shadow_delivery_reports_only_eligibility_metadata(fixture_inputs):
    delivery, inputs = fixture_inputs
    assert hasattr(delivery, "evaluate_shadow_delivery"), "Shadow delivery is missing"
    result = delivery.evaluate_shadow_delivery(NOW, **inputs)
    assert asdict(result) == {
        "day": DAY,
        "refusal": None,
        "payload_sha256": inputs["preparations"][DAY]["payload_sha256"],
        "evidence_revision": REVISION,
    }


def test_shadow_delivery_refuses_unavailable_unverified_or_altered_inputs(
    fixture_inputs,
):
    delivery, inputs = fixture_inputs
    assert hasattr(delivery, "evaluate_shadow_delivery"), "Shadow delivery is missing"

    state = inputs["preparations"][DAY]
    for override, refusal in [
        ({"verifier_version": "v0"}, delivery.DeliveryRefusal.UNSUPPORTED_VERIFIER),
        ({"payload": "tampered"}, delivery.DeliveryRefusal.INVALID_PAYLOAD),
        ({"day": NOW.date().isoformat()}, delivery.DeliveryRefusal.WRONG_DAY),
        ({"status": "skipped"}, delivery.DeliveryRefusal.NOT_READY),
    ]:
        result = delivery.evaluate_shadow_delivery(
            NOW, **(inputs | {"preparations": {DAY: state | override}})
        )
        assert result == delivery.ShadowDeliveryReport(DAY, refusal)

    result = delivery.evaluate_shadow_delivery(NOW, **(inputs | {"preparations": {}}))
    assert result == delivery.ShadowDeliveryReport(
        DAY, delivery.DeliveryRefusal.MISSING_PREPARATION
    )

    result = delivery.evaluate_shadow_delivery(NOW, **(inputs | {"revisions": {}}))
    assert result == delivery.ShadowDeliveryReport(
        DAY, delivery.DeliveryRefusal.INVALID_EVIDENCE
    )
