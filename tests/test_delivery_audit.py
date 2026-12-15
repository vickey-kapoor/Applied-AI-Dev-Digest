import importlib.util
import json
from datetime import date, datetime, timedelta, timezone

import pytest


DAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)


@pytest.fixture
def audit():
    # The frozen comparison also executes new application tests on the base.
    if importlib.util.find_spec("src.delivery_audit") is None:
        return None
    from src import delivery_audit

    return delivery_audit


def test_audit_reapplies_only_missing_events(audit):
    assert audit is not None
    claim = audit.DeliveryAuditEvent(DAY, "a" * 32, "claimed", NOW)
    delivered = audit.DeliveryAuditEvent(DAY, "a" * 32, "delivered", NOW)
    ambiguous = audit.DeliveryAuditEvent(DAY, "b" * 32, "ambiguous_delivery", NOW)
    previous = audit.reconcile_delivery_audit("", [claim]).strip()
    concurrent = audit.reconcile_delivery_audit(previous, [ambiguous])
    result = audit.reconcile_delivery_audit(concurrent, [claim, delivered, delivered])
    assert result.startswith(concurrent)
    lines = [json.loads(line) for line in result.splitlines()]
    assert [item["event_type"] for item in lines] == [
        "claimed",
        "ambiguous_delivery",
        "delivered",
    ]
    assert len({item["event_id"] for item in lines}) == 3
    assert set(lines[-1]) == {
        "event_id",
        "day",
        "attempt_id",
        "event_type",
        "occurred_at",
    }
    equivalent = audit.DeliveryAuditEvent(
        DAY, "a" * 32, "delivered", NOW.astimezone(timezone(timedelta(hours=-6)))
    )
    assert audit.reconcile_delivery_audit(result, [equivalent]) == result


def test_audit_rejects_conflicts_and_invalid_inputs(audit):
    assert audit is not None
    claim = audit.DeliveryAuditEvent(DAY, "a" * 32, "claimed", NOW)
    conflicting = audit.DeliveryAuditEvent(
        DAY, "a" * 32, "claimed", NOW + timedelta(seconds=1)
    )
    history = audit.reconcile_delivery_audit("", [claim])
    with pytest.raises(ValueError, match="Conflicting"):
        audit.reconcile_delivery_audit(history, [conflicting])
    with pytest.raises(ValueError, match="Invalid archived"):
        audit.reconcile_delivery_audit("{}\n", [claim])
    with pytest.raises(ValueError, match="Duplicate archived"):
        audit.reconcile_delivery_audit(history + history, [])
    for event in [
        audit.DeliveryAuditEvent(DAY, "with private text", "claimed", NOW),
        audit.DeliveryAuditEvent(DAY, "a" * 32, "claimed", NOW.replace(tzinfo=None)),
    ]:
        with pytest.raises(ValueError, match="Invalid delivery audit event"):
            audit.reconcile_delivery_audit(history, [event])


def test_audit_checks_stored_identity_and_utc_without_rewriting(audit):
    assert audit is not None
    event = audit.DeliveryAuditEvent(DAY, "a" * 32, "claimed", NOW)
    canonical = audit.reconcile_delivery_audit("", [event])
    legacy_encoding = " " + canonical.replace("+00:00", "Z").rstrip()
    assert audit.reconcile_delivery_audit(legacy_encoding, [event]) == legacy_encoding

    row = json.loads(canonical)
    for changed in (
        dict(row, event_id="0" * 64),
        dict(row, event_type="delivered"),
        dict(row, attempt_id="b" * 32),
        dict(row, day="2026-12-14"),
        dict(row, occurred_at="2026-12-15T07:30:00-06:00"),
        dict(row, occurred_at="2026-12-15T13:30:00"),
        dict(row, chat_id="123"),
    ):
        with pytest.raises(ValueError, match="Invalid archived"):
            audit.reconcile_delivery_audit(json.dumps(changed), [event])
    duplicate_keys = canonical.replace(
        '"event_type":', '"event_type": "delivered", "event_type":'
    )
    with pytest.raises(ValueError, match="Invalid archived"):
        audit.reconcile_delivery_audit(duplicate_keys, [event])
