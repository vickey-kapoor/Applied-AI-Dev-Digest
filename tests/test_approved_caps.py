"""A setting can lower a spending cap but never raise it past the approved one."""

from datetime import datetime, timedelta, timezone

import pytest
from openai import OpenAI

from src import editorial_v2, model_budget
from src.model_budget import (
    DAILY_ENV,
    MONTHLY_ENV,
    BudgetRefused,
    ModelBudget,
    _reservation,
    configured_caps,
)

CENT = 10_000_000
REQUEST = {
    "model": "gpt-6-luna",
    "messages": [{"role": "user", "content": "Assess this."}],
    "max_completion_tokens": 100,
}


@pytest.mark.parametrize(
    "daily, monthly, expected",
    [
        ("70", "700", (70 * CENT, 700 * CENT)),
        ("0.71", "7.01", (70 * CENT, 700 * CENT)),
        ("0.70", "7.00", (70 * CENT, 700 * CENT)),
        ("0.25", "3", (25 * CENT, 300 * CENT)),
    ],
)
def test_settings_cannot_exceed_the_approved_caps(
    monkeypatch, daily, monthly, expected
):
    monkeypatch.setenv(DAILY_ENV, daily)
    monkeypatch.setenv(MONTHLY_ENV, monthly)
    assert configured_caps() == expected


@pytest.mark.parametrize(
    "extra",
    [
        {"tools": [{"type": "function", "function": {"name": "x"}}]},
        {"service_tier": "priority"},
        {"web_search_options": {}},
        {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
        {"messages": [{"role": "user", "content": "x", "audio": {"id": "a"}}]},
    ],
)
def test_a_request_with_an_unpriced_part_is_refused(extra):
    """The caps bound a request only when its whole cost was reserved."""
    price = _reservation(REQUEST)[1]
    assert price > 0 and _reservation({**REQUEST, "timeout": 30})[1] == price
    with pytest.raises(BudgetRefused, match="no known price"):
        _reservation({**REQUEST, **extra})


@pytest.mark.parametrize("days", [-31, -1, 1])
def test_a_real_client_cannot_spend_on_another_day(monkeypatch, days):
    """Each other date would start a fresh allowance."""
    monkeypatch.setenv(DAILY_ENV, "0.70")
    monkeypatch.setenv(MONTHLY_ENV, "7")
    monkeypatch.setattr(model_budget, "_load", lambda month: pytest.fail("reserved"))

    def clock():
        return datetime.now(timezone.utc) + timedelta(days=days)

    client = ModelBudget(clock, billed=True).client(OpenAI(api_key="test"), "draft")
    with pytest.raises(BudgetRefused, match="current time"):
        client.chat.completions.create(**REQUEST)


@pytest.mark.parametrize("real", [True, False])
def test_the_seam_marks_a_real_client_as_billed(monkeypatch, real):
    seen = {}

    class Meter(ModelBudget):
        def __init__(self, clock, **options):
            seen.update(options)
            super().__init__(clock, **options)

    monkeypatch.setattr(editorial_v2, "ModelBudget", Meter)
    monkeypatch.setattr(editorial_v2, "run_preparation", lambda *a, **k: None)
    editorial_v2.run_editorial_preparation(
        "live",
        datetime.now(timezone.utc),
        client=OpenAI(api_key="test") if real else object(),
        collection_slots=[],
        expected_sources=[],
        clock=lambda: datetime.now(timezone.utc),
        read_delivered_identities=lambda _: [],
        require_budget=True,
    )
    assert seen == {"billed": real}


def test_a_real_client_cannot_spend_from_another_database(monkeypatch):
    monkeypatch.setenv(DAILY_ENV, "0.70")
    monkeypatch.setenv(MONTHLY_ENV, "7")
    monkeypatch.setattr(model_budget, "_load", lambda month: pytest.fail("reserved"))
    monkeypatch.setenv("KV_REST_API_URL", "https://second.example")
    meter = ModelBudget(lambda: datetime.now(timezone.utc), billed=True)
    client = meter.client(OpenAI(api_key="test"), "draft")
    with pytest.raises(BudgetRefused, match="record moved"):
        client.chat.completions.create(**REQUEST)
