"""A setting can lower a spending cap but never raise it past the approved one."""

import pytest

from src.model_budget import DAILY_ENV, MONTHLY_ENV, configured_caps

CENT = 10_000_000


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
