"""A real client cannot spend without a cap, nor past it. No network is used."""

import json
import re
from datetime import date
from types import SimpleNamespace

import pytest
from openai import BadRequestError, OpenAI

from src import kv_client
from src.constants import OPENAI_MODEL_RANKING, OPENAI_MODEL_SUMMARY
from src.model_budget import BUDGET_ENV, PRICES, BudgetRefused, DailyBudget
from src.shadow_rehearsal import _MemoryRedis
from tests.test_editorial_v2 import DRAFT, ROW, reply, stage
from tests.test_openai_call import bad_request

DAY = date(2026, 12, 18)
USAGE = SimpleNamespace(
    prompt_tokens=5_000,
    completion_tokens=3_000,
    total_tokens=8_000,
    completion_tokens_details=SimpleNamespace(reasoning_tokens=1_000),
)
ASSESS_COST = 5_000 * 2_000 + 3_000 * 10_000
REQUEST = {
    "model": "gpt-6.1-sol",
    "messages": [{"role": "user", "content": "hello"}],
    "max_completion_tokens": 16_000,
}


class Api(OpenAI):
    """A real client type with its requests answered here instead of sent."""

    def __init__(self, *, usage=USAGE, fail=None):
        super().__init__(api_key="offline")
        self.sent = []
        self.options = []
        self.usage = usage
        self.fail = fail
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.answer))

    def with_options(self, **options):
        self.options.append(options)
        return self

    def answer(self, **body):
        self.sent.append(body)
        if self.fail is not None:
            raise self.fail
        if "assessments" in json.dumps(body.get("response_format", {})):
            prompt = body["messages"][0]["content"]
            count = len(re.findall(r'"index": \d+', prompt))
            content = {"assessments": [{**ROW, "index": i} for i in range(count)]}
        else:
            content = DRAFT
        response = reply(content)
        response.usage = self.usage
        return response


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setattr(kv_client, "_kv_request", _MemoryRedis().request)
    monkeypatch.setenv(BUDGET_ENV, "0.50")
    return DailyBudget("offline", DAY)


def call(budget, api, **changes):
    client = budget.client(api, "assessment")
    return client.chat.completions.create(**{**REQUEST, **changes})


@pytest.mark.parametrize("cap", [None, "", " ", "0", "-1", "nan", "inf", "five"])
def test_no_usable_cap_means_no_request(monkeypatch, cap):
    if cap is None:
        monkeypatch.delenv(BUDGET_ENV, raising=False)
    else:
        monkeypatch.setenv(BUDGET_ENV, cap)
    api = Api()
    result, state, _ = stage(monkeypatch, ["event"], api)
    assert (result.status, result.reason) == ("failed", "budget_refused")
    assert api.sent == [] and "payload" not in state


def test_prepared_record_reports_usage_by_stage_and_model(monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, "0.50")
    api = Api()
    result, state, _ = stage(monkeypatch, [f"event-{n}" for n in range(30)], api)
    assert result.status == "ready" and len(api.sent) == 3
    stages = state["usage"]["stages"]
    assessed = stages[f"assessment:{OPENAI_MODEL_RANKING}"]
    drafted = stages[f"draft:{OPENAI_MODEL_SUMMARY}"]
    assert (assessed["calls"], assessed["unsettled"]) == (2, 0)
    assert assessed["prompt_tokens"] == 10_000 and assessed["reasoning_tokens"] == 2_000
    assert assessed["cost_nanousd"] == 2 * ASSESS_COST and drafted["calls"] == 1
    total = assessed["cost_nanousd"] + drafted["cost_nanousd"]
    assert float(state["usage"]["committed_usd"]) == pytest.approx(total / 1e9)


def test_cap_is_checked_before_sending_and_shared_by_the_whole_day(budget, monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, "0.20")
    api = Api()
    call(budget, api)  # Settles at $0.04 after reserving about $0.16.
    with pytest.raises(BudgetRefused, match="daily"):
        call(DailyBudget("offline", DAY), api)
    assert len(api.sent) == 1
    call(DailyBudget("offline", date(2026, 12, 19)), api)
    assert len(api.sent) == 2


def test_failed_day_still_records_what_was_spent(monkeypatch):
    monkeypatch.setenv(BUDGET_ENV, "0.20")
    api = Api()
    result, state, _ = stage(monkeypatch, [f"event-{n}" for n in range(30)], api)
    assert result.reason == "budget_refused" and len(api.sent) == 1
    assert float(state["usage"]["committed_usd"]) == pytest.approx(ASSESS_COST / 1e9)


@pytest.mark.parametrize("fail", [TimeoutError(), None])
def test_unknown_cost_keeps_the_reservation_without_hidden_retries(budget, fail):
    api = Api(usage=None, fail=fail)
    if fail:
        with pytest.raises(TimeoutError):
            call(budget, api)
    else:
        call(budget, api)
    assert len(api.sent) == 1 and api.options == [{"max_retries": 0}]
    usage = budget.usage()
    assert usage["stages"]["assessment:gpt-6.1-sol"]["unsettled"] == 1
    assert float(usage["committed_usd"]) >= 0.16


def test_rejected_request_returns_its_reservation(budget):
    with pytest.raises(BadRequestError):
        call(budget, Api(fail=bad_request("Invalid value")))
    usage = budget.usage()
    assert usage["committed_usd"] == "0.000000"
    assert usage["stages"]["assessment:gpt-6.1-sol"]["refused"] == 1


@pytest.mark.parametrize(
    "changes", [{"model": "unpriced"}, {"max_completion_tokens": None}, {"n": 2}]
)
def test_unpriced_or_unbounded_request_is_refused(budget, changes):
    api = Api()
    with pytest.raises(BudgetRefused):
        call(budget, api, **changes)
    assert api.sent == []


def test_unreadable_spending_record_blocks_the_request(budget, monkeypatch):
    def broken(*_, **__):
        raise OSError("Redis unavailable")

    monkeypatch.setattr(kv_client, "_kv_request", broken)
    api = Api()
    with pytest.raises(OSError):
        call(budget, api)
    assert api.sent == []


def test_default_models_have_prices():
    assert {"gpt-6.1-sol", "gpt-6-luna"} <= PRICES.keys()
