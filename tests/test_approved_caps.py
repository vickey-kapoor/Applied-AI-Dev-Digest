"""A setting can lower a spending cap but never raise it past the approved one."""

import pytest

from src.model_budget import (
    DAILY_ENV,
    MONTHLY_ENV,
    BudgetRefused,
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
    assert _reservation(REQUEST)[1] > 0
    with pytest.raises(BudgetRefused, match="no known price"):
        _reservation({**REQUEST, **extra})
