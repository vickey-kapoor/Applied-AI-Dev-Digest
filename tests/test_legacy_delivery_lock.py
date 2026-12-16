"""Replay the guarded cutover across Dec 14's pre-hardening claim format."""

import json
from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from src import digest_claim, json_exporter

_CHICAGO = ZoneInfo("America/Chicago")
_PREVIOUS = "2026-12-14"
_TODAY = "2026-12-15"
_NOW = datetime(2026, 12, 15, 12, 1, tzinfo=_CHICAGO)
_LEGACY = {"at": "2026-12-14T12:01:07-06:00"}
_RECEIPT = {
    "date": _PREVIOUS,
    "run_at": "2026-12-14T18:01:50.318864Z",
    "telegram_sent": True,
    "workflow_run_id": "49354891765",
}


@pytest.fixture
def redis_history(monkeypatch, tmp_path):
    data = tmp_path / "digests.json"
    records = {digest_claim.claim_key(_PREVIOUS): json.dumps(_LEGACY)}
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
    monkeypatch.setattr(digest_claim, "kv_get_raw", records.get)
    monkeypatch.setattr(digest_claim, "now_local", lambda: _NOW)
    write = Mock(return_value=True)
    monkeypatch.setattr(digest_claim, "kv_set_if_absent", write)
    data.write_text(json.dumps({"digests": [_RECEIPT]}))
    return records, data, write


def test_previous_legacy_delivery_does_not_block_the_next_day(
    redis_history, monkeypatch, capsys
):
    records, _, write = redis_history
    monkeypatch.setattr("sys.argv", ["digest_claim", "check"])
    monkeypatch.setattr(digest_claim, "_log_to_stderr", lambda: None)

    assert digest_claim.main() == 0
    captured = capsys.readouterr()
    assert captured.out == "true\n"
    write.assert_not_called()

    won, handle = digest_claim.acquire_sending_claim(
        message="synthetic prepared digest"
    )
    assert won and handle.day == _TODAY
    write.assert_called_once()
    assert write.call_args.args[0] == digest_claim.claim_key(_TODAY)
    assert records == {digest_claim.claim_key(_PREVIOUS): json.dumps(_LEGACY)}


@pytest.mark.parametrize(
    "legacy",
    [
        {"forced": True},
        {"at": "2026-12-14T12:01:07"},
        {"at": "2026-12-15T05:00:00-06:00"},
        {"at": "invalid"},
        {"at": 42},
        {},
    ],
)
def test_unproved_legacy_shape_stays_locked(redis_history, legacy):
    records, _, write = redis_history
    records[digest_claim.claim_key(_PREVIOUS)] = json.dumps(legacy)
    with pytest.raises(digest_claim.ClaimAcquisitionError, match="Unreadable previous"):
        digest_claim.can_send_today()
    write.assert_not_called()


@pytest.mark.parametrize(
    "receipts",
    [
        [],
        [_RECEIPT | {"telegram_sent": False}],
        [_RECEIPT | {"delivery_status": "ambiguous_delivery"}],
        [_RECEIPT | {"run_at": "2026-12-14T18:00:00Z"}],
        [_RECEIPT | {"run_at": "2026-12-15T06:00:10Z"}],
        [_RECEIPT | {"run_at": "2026-12-14T18:01:50"}],
        [_RECEIPT | {"workflow_run_id": ""}],
        [_RECEIPT, _RECEIPT],
    ],
)
def test_incomplete_or_conflicting_history_stays_locked(redis_history, receipts):
    _, data, write = redis_history
    data.write_text(json.dumps({"digests": receipts}))
    with pytest.raises(digest_claim.ClaimAcquisitionError, match="Unreadable previous"):
        digest_claim.can_send_today()
    write.assert_not_called()


def test_corrupt_history_today_claim_and_cross_midnight_keep_existing_guards(
    redis_history,
):
    records, data, write = redis_history
    data.write_text("{")
    with pytest.raises(digest_claim.ClaimAcquisitionError, match="Unreadable previous"):
        digest_claim.can_send_today()

    records[digest_claim.claim_key(_TODAY)] = json.dumps(_LEGACY)
    with pytest.raises(
        digest_claim.ClaimAcquisitionError, match="Unreadable delivery claim"
    ):
        digest_claim.can_send_today()
    del records[digest_claim.claim_key(_TODAY)]

    for status in [
        {"status": "sending"},
        {"status": "delivered", "crossed_midnight": True},
        {"status": "ambiguous_delivery", "crossed_midnight": True},
    ]:
        records[digest_claim.claim_key(_PREVIOUS)] = json.dumps(status)
        assert digest_claim.can_send_today() is False
    write.assert_not_called()
