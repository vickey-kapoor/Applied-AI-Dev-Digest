"""Trials and the live morning digest stay within one monthly limit together."""

import os
from datetime import datetime, timezone

import pytest

MONTHLY = "DIGEST_MONTHLY_MODEL_BUDGET_USD"
TRIAL_TIME = datetime(2026, 12, 30, 11, tzinfo=timezone.utc)
LATER = datetime(2027, 2, 1, 11, tzinfo=timezone.utc)


def share(monkeypatch, value, *, trial, now=TRIAL_TIME):
    from src.trial_share import apply_monthly_share

    monkeypatch.setenv(MONTHLY, value)
    apply_monthly_share(now, trial=trial)
    return os.environ[MONTHLY]


@pytest.mark.parametrize("limit", ["7.00", "3", "1.50", "0.40", "70"])
def test_both_together_never_exceed_the_limit(monkeypatch, limit):
    trial = float(share(monkeypatch, limit, trial=True))
    live = float(share(monkeypatch, limit, trial=False))
    assert trial <= 1.5 and live >= 0
    assert trial + live == pytest.approx(min(float(limit), 7))


@pytest.mark.parametrize("trial", [True, False])
@pytest.mark.parametrize("value", ["", "x", "NaN", "Infinity", "7e0", "+7", "-1"])
def test_malformed_limit_is_left_for_the_meter_to_refuse(monkeypatch, value, trial):
    from src.model_budget import DAILY_ENV, BudgetRefused, configured_caps

    monkeypatch.setenv(DAILY_ENV, "0.70")
    assert share(monkeypatch, value, trial=trial) == value
    with pytest.raises(BudgetRefused):
        configured_caps()


def test_later_months_give_the_live_digest_everything(monkeypatch):
    assert share(monkeypatch, "7.00", trial=False, now=LATER) == "7.00"


@pytest.mark.parametrize(
    "name, expected", [("morning", "5.50"), ("morning_trial", "1.50")]
)
def test_each_command_applies_its_own_share(monkeypatch, name, expected):
    import importlib
    from types import SimpleNamespace

    command = importlib.import_module(f"src.{name}")
    monkeypatch.setenv(MONTHLY, "7.00")
    seen = []
    monkeypatch.setattr(
        command,
        "from_environment",
        lambda _: SimpleNamespace(now=lambda: TRIAL_TIME),
    )
    monkeypatch.setattr(
        command, "run", lambda *_: seen.append(os.environ[MONTHLY]) or {"status": "x"}
    )
    command.main(["prepare"], {})
    assert seen == [expected]
