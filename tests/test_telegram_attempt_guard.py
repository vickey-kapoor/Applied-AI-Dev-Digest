from datetime import datetime, timedelta
from inspect import signature
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
import requests

from src import telegram_sender

_CUTOFF = datetime(2026, 12, 15, 8, tzinfo=ZoneInfo("America/Chicago"))


def _options(gate):
    # The frozen comparison runs against the existing sender too. An older
    # sender without this gate still runs with the same claim and transport.
    if "before_attempt" in signature(telegram_sender.send_telegram_message).parameters:
        return {"before_attempt": gate}
    return {}


def _accepted():
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 1}}
    return response


def test_pre_connect_retry_cannot_cross_prepared_delivery_cutoff(
    monkeypatch, claim_for
):
    message = "Prepared payload"
    claim = claim_for(message)
    now = _CUTOFF - timedelta(seconds=1)
    observed = []
    post = Mock(side_effect=[requests.ConnectTimeout("connect timeout"), _accepted()])
    monkeypatch.setattr(telegram_sender.requests, "post", post)

    def advance(_seconds):
        nonlocal now
        now = _CUTOFF

    monkeypatch.setattr("src.utils.retry.time.sleep", advance)

    def gate():
        observed.append(now)
        if now >= _CUTOFF:
            raise telegram_sender.PreDeliveryError("Delivery window closed")

    refusal = None
    try:
        telegram_sender.send_telegram_message(
            "test-token", "test-chat", message, claim=claim, **_options(gate)
        )
    except telegram_sender.PreDeliveryError as exc:
        refusal = exc

    assert post.call_count == 1, "A retry started at the exclusive cutoff"
    assert str(refusal) == "Delivery window closed"
    assert observed == [_CUTOFF - timedelta(seconds=1), _CUTOFF]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_prepared_attempt_gate_preserves_retry_policy(
    monkeypatch, claim_for, ambiguous
):
    message = "Prepared payload"
    claim = claim_for(message)
    events = []
    error = (
        requests.ReadTimeout("request uncertain")
        if ambiguous
        else requests.ConnectTimeout("no connection")
    )

    def post(*args, **kwargs):
        events.append("post")
        assert kwargs["json"]["text"] == message
        assert kwargs["allow_redirects"] is False
        if events.count("post") == 1:
            raise error
        return _accepted()

    monkeypatch.setattr(telegram_sender.requests, "post", post)
    monkeypatch.setattr("src.utils.retry.time.sleep", lambda _: None)

    options = _options(lambda: events.append("gate"))
    if ambiguous:
        with pytest.raises(telegram_sender.AmbiguousDeliveryError):
            telegram_sender.send_telegram_message(
                "test-token", "test-chat", message, claim=claim, **options
            )
        assert events == ["gate", "post"]
    else:
        assert (
            telegram_sender.send_telegram_message(
                "test-token", "test-chat", message, claim=claim, **options
            )
            is True
        )
        assert events == ["gate", "post", "gate", "post"]
