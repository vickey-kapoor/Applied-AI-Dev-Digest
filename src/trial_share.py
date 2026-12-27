"""Hold trial mornings and the live morning digest to one monthly limit together.

They keep their spending records in different databases, so neither can see what
the other spent. In a month that allows trials, a trial may use only a fixed
share, and the live digest leaves that share alone even if no trial ran. After
the listed months the live digest has the whole limit and trials are refused.
"""

import os
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from src.model_budget import MONTHLY_ENV

TRIAL_MONTHS = ("2026-12", "2027-01")
TRIAL_SHARE_USD = Decimal("1.50")
# The owner's limit for both together. A higher setting does not raise it.
TOGETHER_USD = Decimal(7)


def trial_month(now: datetime) -> bool:
    return now.astimezone(ZoneInfo("America/Chicago")).strftime("%Y-%m") in TRIAL_MONTHS


def apply_monthly_share(now: datetime, *, trial: bool) -> None:
    """Lower this process's monthly cap to its own share. Never raise it."""
    if not trial_month(now):
        return
    try:
        cap = min(Decimal(os.environ.get(MONTHLY_ENV, "").strip()), TOGETHER_USD)
    except InvalidOperation:
        return  # Unset or malformed. The spending meter refuses it.
    if not cap.is_finite():
        return
    share = min(cap, TRIAL_SHARE_USD)
    os.environ[MONTHLY_ENV] = str(share if trial else cap - share)
