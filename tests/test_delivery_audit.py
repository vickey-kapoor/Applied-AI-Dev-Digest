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
