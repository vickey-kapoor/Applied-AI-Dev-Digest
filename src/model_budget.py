"""Hard daily spending cap for the prepared digest, with usage per stage and model.

Each request reserves its worst possible cost in Redis before it is sent and is
settled to the reported usage afterwards. A crash, a timeout or a missing usage
block leaves the full reservation counted, so retries cannot exceed the cap.
"""

import json
import os
from datetime import date
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any

from openai import BadRequestError, OpenAI

from src.collection_store import _hash
from src.kv_client import kv_compare_and_set, kv_get_raw, kv_set_if_absent
from src.openai_call import _int_or_none

BUDGET_ENV = "DIGEST_DAILY_MODEL_BUDGET_USD"
# Input and output price in nano-dollars per token, from src/constants.py.
# A model without a listed price cannot be called.
PRICES = {"gpt-6.1-sol": (2_000, 10_000), "gpt-6-luna": (100, 500)}
_NANO = 10**9
_LEDGER_TTL = 40 * 24 * 60 * 60
_MAX_WRITE_ATTEMPTS = 4
# Tokens the API adds around one message. Text itself never exceeds its bytes.
_ENVELOPE_TOKENS = 1_000


class BudgetRefused(RuntimeError):
    """A paid request was blocked before it was sent."""


def configured_cap() -> int:
    """Return the daily cap in nano-dollars. Unset or invalid means no calls."""
    raw = os.environ.get(BUDGET_ENV, "").strip()
    try:
        cap = Decimal(raw)
    except InvalidOperation:
        raise BudgetRefused(f"{BUDGET_ENV} is not set to an amount") from None
    if not cap.is_finite() or cap <= 0:
        raise BudgetRefused(f"{BUDGET_ENV} must be a positive amount")
    return int(cap * _NANO)


def _reservation(request: dict) -> tuple[str, int]:
    model = request.get("model")
    if model not in PRICES:
        raise BudgetRefused("The configured model has no listed price")
    ceiling = request.get("max_completion_tokens", request.get("max_tokens"))
    if type(ceiling) is not int or ceiling < 1 or request.get("n", 1) != 1:
        raise BudgetRefused("The request has no bounded reply")
    sent = json.dumps(
        [request.get("messages"), request.get("response_format")], ensure_ascii=False
    )
    tokens = len(sent.encode("utf-8")) + _ENVELOPE_TOKENS
    price_in, price_out = PRICES[model]
    return model, tokens * price_in + ceiling * price_out


class DailyBudget:
    """One namespace and Chicago day of model spending, shared by every attempt."""

    def __init__(self, namespace: str, day: date) -> None:
        self._day = day.isoformat()
        self._key = f"model-budget:{_hash(namespace)}:{self._day}"

    def _load(self) -> tuple[str | None, dict]:
        raw = kv_get_raw(self._key)
        if raw is None:
            return None, {"day": self._day, "committed_nanousd": 0, "stages": {}}
        ledger = json.loads(raw)
        if (
            not isinstance(ledger, dict)
            or ledger.get("day") != self._day
            or type(ledger.get("committed_nanousd")) is not int
            or ledger["committed_nanousd"] < 0
            or not isinstance(ledger.get("stages"), dict)
        ):
            raise ValueError("Model spending record is inconsistent")
        return raw, ledger

    def _add(self, stage: str, model: str, cap: int | None, **changes: int) -> None:
        """Apply counters atomically. With a cap, refuse to go over it."""
        for _ in range(_MAX_WRITE_ATTEMPTS):
            raw, ledger = self._load()
            ledger["committed_nanousd"] += changes["cost_nanousd"]
            if cap is not None and ledger["committed_nanousd"] > cap:
                raise BudgetRefused("The request could exceed the daily model budget")
            row = ledger["stages"].setdefault(f"{stage}:{model}", {})
            for name, change in changes.items():
                row[name] = row.get(name, 0) + change
            if (
                kv_set_if_absent(self._key, ledger, _LEDGER_TTL)
                if raw is None
                else kv_compare_and_set(self._key, raw, ledger, _LEDGER_TTL)
            ):
                return
        raise RuntimeError("Model spending record changed during every write attempt")

    def usage(self) -> dict:
        """Return the day's spending by stage and model, across all attempts."""
        _, ledger = self._load()
        spent = Decimal(ledger["committed_nanousd"]) / _NANO
        return {
            "committed_usd": str(spent.quantize(Decimal("0.000001"), ROUND_CEILING)),
            "stages": ledger["stages"],
        }

    def client(self, inner: OpenAI, stage: str) -> Any:
        """Wrap a client so that no request leaves without a reservation."""
        # A hidden SDK retry would be billed without a reservation of its own.
        once = inner.with_options(max_retries=0)

        def create(**request: Any) -> Any:
            cap = configured_cap()
            model, reserved = _reservation(request)
            self._add(stage, model, cap, calls=1, unsettled=1, cost_nanousd=reserved)
            try:
                response = once.chat.completions.create(**request)
            except BadRequestError:
                # Rejected before generation, so nothing is billed.
                self._add(
                    stage,
                    model,
                    None,
                    calls=-1,
                    unsettled=-1,
                    refused=1,
                    cost_nanousd=-reserved,
                )
                raise
            self._settle(stage, model, reserved, getattr(response, "usage", None))
            return response

        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

    def _settle(self, stage: str, model: str, reserved: int, usage: Any) -> None:
        prompt = _int_or_none(getattr(usage, "prompt_tokens", None))
        completion = _int_or_none(getattr(usage, "completion_tokens", None))
        if prompt is None or completion is None or min(prompt, completion) < 0:
            return  # Unknown cost. Keep the whole reservation.
        details = getattr(usage, "completion_tokens_details", None)
        price_in, price_out = PRICES[model]
        self._add(
            stage,
            model,
            None,
            unsettled=-1,
            prompt_tokens=prompt,
            completion_tokens=completion,
            reasoning_tokens=_int_or_none(getattr(details, "reasoning_tokens", None))
            or 0,
            cost_nanousd=prompt * price_in + completion * price_out - reserved,
        )
