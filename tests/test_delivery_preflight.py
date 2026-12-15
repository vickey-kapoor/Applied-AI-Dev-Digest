import importlib.util
from datetime import date, datetime, timezone

import pytest

NOW = datetime(2026, 12, 15, 5, 50, tzinfo=timezone.utc)
DAY = date(2026, 12, 14)
SOURCE = "https://example.org/project_release"
REVISION = "a" * 64


@pytest.fixture
def inputs(monkeypatch):
    if importlib.util.find_spec("src.delivery_preflight") is None:
        return None

    from src import delivery_preflight
    from src.prepared_brief import prepare_brief

    brief = prepare_brief(
        {
            "what_changed": "The parser accepts configuration files.",
            "how_it_works": "It loads the settings from the configuration file.",
            "architecture": "Settings are passed to the parser.",
            "why_it_matters": "Configuration files can be shared across runs.",
            "limitations": "The source does not discuss compatibility.",
            "experiment": "Try parsing a document with the default settings.",
            "primary_source": SOURCE,
        },
        verified_primary_source=SOURCE,
        evidence_revision=REVISION,
        evidence_text="The parser accepts configuration files.",
    )
    state = {
        "day": DAY.isoformat(),
        "status": "ready",
        "verifier_version": "v1",
        "snapshot_id": "frozen",
        "evidence_revision": REVISION,
        "payload": brief.payload,
        "payload_sha256": brief.payload_sha256,
    }
    snapshot = {"id": "frozen", "inputs": {"revisions": [REVISION]}}
    evidence = {"source_url": SOURCE, "evidence": "Grounded source text."}

    def load_preparation(namespace, day):
        assert namespace == "shadow"
        assert day == DAY
        return state

    monkeypatch.setattr(delivery_preflight, "read_preparation", load_preparation)
    monkeypatch.setattr(delivery_preflight, "read_snapshot", lambda *args: snapshot)
    monkeypatch.setattr(delivery_preflight, "read_revision", lambda *args: evidence)
    return delivery_preflight, state, snapshot, evidence


def test_preflight_binds_chicago_day_and_exact_payload(inputs):
    assert inputs is not None, "Delivery preflight has not been implemented"
    delivery, state, _, _ = inputs
    assert delivery.preflight_prepared_delivery(
        "shadow", NOW, verifier_version="v1"
    ) == (
        delivery.PreparedDelivery(
            DAY, state["payload"], state["payload_sha256"], SOURCE, REVISION
        )
    )
    state["day"] = NOW.date().isoformat()
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.WRONG_DAY
    )


def test_preflight_rejects_unready_unverified_and_modified_payload(inputs):
    assert inputs is not None, "Delivery preflight has not been implemented"
    delivery, state, _, _ = inputs
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v2")
        is delivery.DeliveryRefusal.UNSUPPORTED_VERIFIER
    )
    state["status"] = "skipped"
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.NOT_READY
    )
    state["status"] = "ready"
    state["payload"] += " appended"
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.INVALID_PAYLOAD
    )
    with pytest.raises(ValueError, match="timezone"):
        delivery.preflight_prepared_delivery(
            "shadow", NOW.replace(tzinfo=None), verifier_version="v1"
        )
    with pytest.raises(ValueError, match="verifier"):
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version=" ")


def test_preflight_rejects_evidence_outside_snapshot_or_wrong_source(
    inputs, monkeypatch
):
    assert inputs is not None, "Delivery preflight has not been implemented"
    delivery, state, snapshot, evidence = inputs
    snapshot["inputs"]["revisions"] = []
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.INVALID_EVIDENCE
    )
    snapshot["inputs"]["revisions"] = [REVISION]
    evidence["source_url"] = "https://example.org/other"
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.INVALID_EVIDENCE
    )
    evidence["source_url"] = "http://127.0.0.1"
    state["payload"] = str(state["payload"]).split("*Primary source*")[0] + (
        "*Primary source*\nhttp://127.0.0.1"
    )
    state["payload_sha256"] = delivery.payload_hash(state["payload"])
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.INVALID_EVIDENCE
    )

    def missing_revision(*args):
        raise ValueError("missing revision")

    monkeypatch.setattr(delivery, "read_revision", missing_revision)
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.INVALID_EVIDENCE
    )


def test_preflight_refuses_missing_corrupt_and_unavailable_storage(inputs, monkeypatch):
    assert inputs is not None, "Delivery preflight has not been implemented"
    delivery, _, _, _ = inputs

    def corrupt(*args):
        raise ValueError("invalid stored data")

    def unavailable(*args):
        raise OSError("connection unavailable")

    monkeypatch.setattr(delivery, "read_snapshot", unavailable)
    assert (
        delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
        is delivery.DeliveryRefusal.STORAGE_UNAVAILABLE
    )
    for load, reason in [
        (lambda *args: None, delivery.DeliveryRefusal.MISSING_PREPARATION),
        (corrupt, delivery.DeliveryRefusal.INVALID_PREPARATION),
        (unavailable, delivery.DeliveryRefusal.STORAGE_UNAVAILABLE),
    ]:
        monkeypatch.setattr(delivery, "read_preparation", load)
        assert (
            delivery.preflight_prepared_delivery("shadow", NOW, verifier_version="v1")
            is reason
        )
