"""Hard daily and monthly spending caps for the prepared digest.

Each request reserves its worst possible cost in Redis before it is sent and is
settled to the reported usage afterwards. One record holds a whole Chicago month,
so a single atomic write reserves against both caps. Whatever stays uncertain
(a crash, a timeout, a missing usage block, a lost Redis reply) keeps the full
reservation, so an error can overstate spending but not understate it.
"""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from openai import BadRequestError

from src.kv_client import kv_compare_and_set, kv_get_raw, kv_set_if_absent
from src.logger import get_logger
from src.openai_call import _int_or_none, _refused_argument

logger = get_logger(__name__)

DAILY_ENV = "DIGEST_DAILY_MODEL_BUDGET_USD"
MONTHLY_ENV = "DIGEST_MONTHLY_MODEL_BUDGET_USD"
# Input and output price in nano-dollars per token, from src/constants.py.
# A model without a listed price cannot be called.
PRICES = {"gpt-6.1-sol": (2_000, 10_000), "gpt-6-luna": (100, 500)}
_NANO = 10**9
# The most the owner approved, in nano-dollars. A setting can lower a cap, never
# raise it past these. Quality checks rely on them to pass changes that only
# alter metered requests, so raising one needs the owner.
APPROVED_DAILY = 700_000_000
APPROVED_MONTHLY = 7_000_000_000
_CHICAGO = ZoneInfo("America/Chicago")
_AMOUNT = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,6})?")
# Longer than any month, and renewed by every write.
_LEDGER_TTL = 40 * 24 * 60 * 60
_MAX_WRITE_ATTEMPTS = 6
_CLOCK_TOLERANCE = timedelta(minutes=5)
# The database that holds the record, as the job started.
_STORE_ENV = "KV_REST_API_URL"
_STORE = os.environ.get(_STORE_ENV)
# Tokens the API adds around one message. Text itself never exceeds its bytes.
_ENVELOPE_TOKENS = 1_000


# Every field whose cost `_reservation` covers or that costs nothing by itself.
# Tools, files, images, audio, search and service tiers are billed in ways that
# it does not price, so a request that carries any other field is refused.
_PRICED_FIELDS = {
    "model",
    "messages",
    "response_format",
    "max_completion_tokens",
    "max_tokens",
    "temperature",
    "reasoning_effort",
    "n",
    "timeout",
}


class BudgetRefused(RuntimeError):
    """A paid request was blocked before it was sent."""


def _cap(name: str, approved: int) -> int:
    raw = os.environ.get(name, "").strip()
    cap = int(Decimal(raw) * _NANO) if _AMOUNT.fullmatch(raw) else 0
    if cap <= 0:
        raise BudgetRefused(f"{name} is not set to a positive dollar amount")
    return min(cap, approved)


def configured_caps() -> tuple[int, int]:
    """Return the daily and monthly caps in nano-dollars. Both are required."""
    return _cap(DAILY_ENV, APPROVED_DAILY), _cap(MONTHLY_ENV, APPROVED_MONTHLY)


def _reservation(request: dict) -> tuple[str, int]:
    model = request.get("model")
    if model not in PRICES:
        raise BudgetRefused("The configured model has no listed price")
    if not _PRICED_FIELDS.issuperset(request) or not all(
        set(message) == {"role", "content"} and isinstance(message["content"], str)
        for message in request.get("messages", ())
    ):
        raise BudgetRefused("The request has a part with no known price")
    ceiling = request.get("max_completion_tokens", request.get("max_tokens"))
    if type(ceiling) is not int or ceiling < 1 or request.get("n", 1) != 1:
        raise BudgetRefused("The request has no bounded reply")
    sent = json.dumps(
        [request.get("messages"), request.get("response_format")], ensure_ascii=False
    )
    tokens = len(sent.encode("utf-8")) + _ENVELOPE_TOKENS
    price_in, price_out = PRICES[model]
    return model, tokens * price_in + ceiling * price_out


@dataclass(frozen=True)
class _Reservation:
    token: str
    day: str
    label: str
    amount: int


def _key(month: str) -> str:
    # Not split by namespace: the caps limit the account, not one pipeline.
    return f"model-budget:{month}"


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _load(month: str) -> tuple[str | None, dict]:
    raw = kv_get_raw(_key(month))
    if raw is None:
        return None, {"month": month, "days": {}, "open": {}}
    ledger = json.loads(raw)
    if (
        not isinstance(ledger, dict)
        or ledger.get("month") != month
        or not isinstance(ledger.get("days"), dict)
        or not isinstance(ledger.get("open"), dict)
        or not all(
            day.startswith(month + "-")
            and isinstance(row, dict)
            and _count(row.get("committed_nanousd"))
            and isinstance(row.get("stages"), dict)
            for day, row in ledger["days"].items()
        )
    ):
        raise ValueError("Model spending record is inconsistent")
    return raw, ledger


def _save(raw: str | None, ledger: dict) -> bool:
    key = _key(ledger["month"])
    if raw is None:
        return kv_set_if_absent(key, ledger, _LEDGER_TTL)
    return kv_compare_and_set(key, raw, ledger, _LEDGER_TTL)


def _apply(ledger: dict, held: _Reservation, **changes: int) -> None:
    row = ledger["days"].setdefault(held.day, {"committed_nanousd": 0, "stages": {}})
    row["committed_nanousd"] += changes["cost_nanousd"]
    stage = row["stages"].setdefault(held.label, {})
    for name, change in changes.items():
        stage[name] = stage.get(name, 0) + change


def _month_total(ledger: dict) -> int:
    return sum(row["committed_nanousd"] for row in ledger["days"].values())


def _usd(nano: int) -> str:
    amount = Decimal(nano) / _NANO
    return str(amount.quantize(Decimal("0.000001"), ROUND_CEILING))


class ModelBudget:
    """Meter requests against the Chicago day and month in which each is sent."""

    def __init__(self, clock: Callable[[], datetime], *, billed: bool = False) -> None:
        """`billed` marks a real client, which may only spend from today's record."""
        self._clock = clock
        self._last_day: str | None = None
        self._billed = billed

    def _today(self) -> str:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("The spending clock must include a timezone")
        if self._billed:
            # Another date or another database would each start a new allowance.
            if abs(now - datetime.now(timezone.utc)) > _CLOCK_TOLERANCE:
                raise BudgetRefused("The spending clock does not show the current time")
            if os.environ.get(_STORE_ENV) != _STORE:
                raise BudgetRefused("The spending record moved during the run")
        return now.astimezone(_CHICAGO).date().isoformat()

    def _reserve(self, label: str, amount: int) -> _Reservation:
        """Hold the worst cost against both caps, or refuse."""
        daily, monthly = configured_caps()
        request = uuid4().hex
        for _ in range(_MAX_WRITE_ATTEMPTS):
            day = self._today()
            held = _Reservation(f"{request}:{day}", day, label, amount)
            raw, ledger = _load(day[:7])
            # Present already when Redis applied a write but its reply was lost.
            if held.token not in ledger["open"]:
                _apply(ledger, held, calls=1, unsettled=1, cost_nanousd=amount)
                ledger["open"][held.token] = amount
                if ledger["days"][day]["committed_nanousd"] > daily:
                    raise BudgetRefused("The request could exceed the daily budget")
                if _month_total(ledger) > monthly:
                    raise BudgetRefused("The request could exceed the monthly budget")
                if not _save(raw, ledger):
                    continue
            # Past midnight the request belongs to a new day. Reserve again there
            # and leave the old reservation counted.
            if self._today() == day:
                self._last_day = day
                return held
        raise RuntimeError("Model spending record changed during every write attempt")

    def _settle(self, held: _Reservation, **changes: int) -> None:
        """Replace one reservation with its real cost, at most once."""
        try:
            for _ in range(_MAX_WRITE_ATTEMPTS):
                raw, ledger = _load(held.day[:7])
                if ledger["open"].pop(held.token, None) is None:
                    return  # Settled already. Its first reply was lost.
                _apply(ledger, held, unsettled=-1, **changes)
                if _save(raw, ledger):
                    return
            logger.warning("Model spending stays reserved: too many concurrent writes")
        except Exception as error:
            # The reply is already paid for, so keep it and overstate the cost.
            logger.warning("Model spending stays reserved: %s", type(error).__name__)

    def usage(self) -> dict:
        """Return spending by stage and model for the day of the last request."""
        day = self._last_day or self._today()
        _, ledger = _load(day[:7])
        row = ledger["days"].get(day, {"committed_nanousd": 0, "stages": {}})
        return {
            "day": day,
            "committed_usd": _usd(row["committed_nanousd"]),
            "month_committed_usd": _usd(_month_total(ledger)),
            "stages": row["stages"],
        }

    def client(self, inner: Any, stage: str) -> Any:
        """Wrap a client so that no request leaves without a reservation."""

        def create(**request: Any) -> Any:
            model, amount = _reservation(request)
            # A hidden SDK retry would be billed without its own reservation.
            single = getattr(inner, "with_options", None)
            if single is None:
                raise BudgetRefused("The client cannot turn off its own retries")
            once = single(max_retries=0)
            held = self._reserve(f"{stage}:{model}", amount)
            try:
                response = once.chat.completions.create(**request)
            except BadRequestError as error:
                # Only a refused argument proves that nothing was generated.
                if _refused_argument(error, request) is not None:
                    self._settle(held, calls=-1, refused=1, cost_nanousd=-amount)
                raise
            self._settle_usage(held, model, getattr(response, "usage", None))
            return response

        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

    def _settle_usage(self, held: _Reservation, model: str, usage: Any) -> None:
        prompt = _int_or_none(getattr(usage, "prompt_tokens", None))
        completion = _int_or_none(getattr(usage, "completion_tokens", None))
        if prompt is None or completion is None or prompt < 1 or completion < 0:
            return  # Unknown cost. Keep the whole reservation.
        details = getattr(usage, "completion_tokens_details", None)
        price_in, price_out = PRICES[model]
        self._settle(
            held,
            prompt_tokens=prompt,
            completion_tokens=completion,
            reasoning_tokens=_int_or_none(getattr(details, "reasoning_tokens", None))
            or 0,
            cost_nanousd=prompt * price_in + completion * price_out - held.amount,
        )
