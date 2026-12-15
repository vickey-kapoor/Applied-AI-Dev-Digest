import importlib.util
import json
from datetime import datetime, timezone

import pytest

from src import preparation_state

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)


def test_malformed_ready_payload_is_refused(monkeypatch):
    has_preflight = importlib.util.find_spec("src.delivery_preflight") is not None
    if has_preflight:
        from src import delivery_preflight

    for invalid_payload in (None, 42, False, [], {}):
        raw = json.dumps(
            {
                "day": NOW.date().isoformat(),
                "status": "ready",
                "version": 2,
                "attempts": 1,
                "payload": invalid_payload,
                "payload_sha256": "a" * 64,
            }
        )
        monkeypatch.setattr(preparation_state, "kv_get_raw", lambda key: raw)

        try:
            if has_preflight:
                result = delivery_preflight.preflight_prepared_delivery(
                    "shadow", NOW, verifier_version="v1"
                )
                assert result is delivery_preflight.DeliveryRefusal.INVALID_PREPARATION
            else:
                # The frozen base predates preflight but already has the loader.
                with pytest.raises(ValueError, match="payload type"):
                    preparation_state.read_preparation("shadow", NOW.date())
        except AttributeError as exc:
            pytest.fail(
                f"Preparation hashed an invalid payload instead of refusing it: {exc}"
            )
