"""A real client cannot spend without a cap, nor past it. No network is used."""

import ast
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openai import BadRequestError, OpenAI

from src import editorial_v2, kv_client
from src.constants import OPENAI_MODEL_RANKING, OPENAI_MODEL_SUMMARY
from src.model_budget import (
    DAILY_ENV,
    MONTHLY_ENV,
    PRICES,
    BudgetRefused,
    ModelBudget,
)
from src.shadow_rehearsal import _MemoryRedis
from tests.offline_stage import metered_stage
from tests.test_editorial_v2 import DRAFT, ROW, client_for, reply
from tests.test_openai_call import bad_request

NOW = datetime(2026, 12, 18, 11, tzinfo=timezone.utc)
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


def set_caps(monkeypatch, daily="0.50", monthly="10"):
    for name, cap in ((DAILY_ENV, daily), (MONTHLY_ENV, monthly)):
        if cap is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, cap)


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setattr(kv_client, "_kv_request", _MemoryRedis().request)
    set_caps(monkeypatch)
    return ModelBudget(lambda: NOW)


def call(budget, api, **changes):
    client = budget.client(api, "assessment")
    return client.chat.completions.create(**{**REQUEST, **changes})


@pytest.mark.parametrize("period", ["daily", "monthly"])
@pytest.mark.parametrize(
    "cap", [None, "", " ", "0", "-1", "nan", "inf", "five", "1e9", "0.0000001"]
)
def test_no_usable_cap_means_no_request(monkeypatch, period, cap):
    set_caps(monkeypatch, **{period: cap})
    api = Api()
    result, state, _ = metered_stage(monkeypatch, ["event"], api)
    assert (result.status, result.reason) == ("failed", "budget_refused")
    assert api.sent == [] and "payload" not in state


def test_prepared_record_reports_usage_by_stage_and_model(monkeypatch):
    set_caps(monkeypatch)
    api = Api()
    result, state, _ = metered_stage(
        monkeypatch, [f"event-{n}" for n in range(30)], api
    )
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
    set_caps(monkeypatch, daily="0.20")
    api = Api()
    call(budget, api)  # Settles at $0.04 after reserving about $0.16.
    with pytest.raises(BudgetRefused, match="daily"):
        call(ModelBudget(lambda: NOW), api)
    assert len(api.sent) == 1
    call(ModelBudget(lambda: NOW + timedelta(days=1)), api)
    assert len(api.sent) == 2


def test_failed_day_still_records_what_was_spent(monkeypatch):
    set_caps(monkeypatch, daily="0.20")
    api = Api()
    result, state, _ = metered_stage(
        monkeypatch, [f"event-{n}" for n in range(30)], api
    )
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
        call(budget, Api(fail=bad_request("Unsupported: max_completion_tokens")))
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


def test_other_rejections_keep_the_reservation(budget):
    """A 400 for reaching the token limit can follow billed reasoning."""
    with pytest.raises(BadRequestError):
        call(budget, Api(fail=bad_request("Model output limit was reached")))
    assert float(budget.usage()["committed_usd"]) >= 0.16


def test_monthly_cap_binds_across_days_and_restarts_next_month(monkeypatch, budget):
    set_caps(monkeypatch, monthly="0.21")
    api = Api()
    for days in (0, 1):
        call(ModelBudget(lambda: NOW + timedelta(days=days)), api)
    third = ModelBudget(lambda: NOW + timedelta(days=2))
    with pytest.raises(BudgetRefused, match="monthly"):
        call(third, api)
    assert len(api.sent) == 2
    assert third.usage()["month_committed_usd"] == "0.080000"
    # 05:59 UTC on January 1 is still December in Chicago.
    for minute, refused in ((359, True), (360, False)):
        late = datetime(2027, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minute)
        if refused:
            with pytest.raises(BudgetRefused, match="monthly"):
                call(ModelBudget(lambda: late), api)
        else:
            call(ModelBudget(lambda: late), api)


def test_month_change_while_reserving_counts_in_both_months(monkeypatch, budget):
    before = datetime(2027, 1, 1, 5, 59, 59, tzinfo=timezone.utc)
    after = before + timedelta(seconds=2)
    times = [before, after]
    crossing = ModelBudget(lambda: times.pop(0) if times else after)
    api = Api(usage=None)
    call(crossing, api)
    assert len(api.sent) == 1
    assert crossing.usage()["day"] == "2027-01-01"
    for moment in (before, after):
        spent = ModelBudget(lambda: moment).usage()["month_committed_usd"]
        assert float(spent) >= 0.16


def test_reply_after_midnight_settles_in_the_month_it_was_sent(budget):
    before = datetime(2027, 1, 1, 5, 59, 59, tzinfo=timezone.utc)
    now = [before]

    class Slow(Api):
        def answer(self, **body):
            now[0] = before + timedelta(minutes=2)
            return super().answer(**body)

    call(ModelBudget(lambda: now[0]), Slow())
    december = ModelBudget(lambda: before).usage()
    assert december["month_committed_usd"] == "0.040000"
    january = ModelBudget(lambda: now[0]).usage()
    assert january["month_committed_usd"] == "0.000000"


def test_lost_redis_replies_never_understate_spending(monkeypatch):
    """Every write is applied, its reply is lost once, and the client retries."""
    redis, lost = _MemoryRedis(), set()

    def flaky(method, path, body):
        result = redis.request(method, path, body)
        written = json.dumps(body)
        if body[0] != "GET" and result["result"] and written not in lost:
            lost.add(written)
            raise OSError("reply lost")
        return result

    monkeypatch.setattr(kv_client, "_kv_request", flaky)
    monkeypatch.setattr("time.sleep", lambda _: None)
    set_caps(monkeypatch)
    budget, api = ModelBudget(lambda: NOW), Api()
    call(budget, api)
    call(budget, api)
    row = budget.usage()["stages"]["assessment:gpt-6.1-sol"]
    assert len(lost) == 4 and (row["calls"], row["unsettled"]) == (2, 0)
    assert row["cost_nanousd"] == 2 * ASSESS_COST


def test_concurrent_attempts_cannot_pass_the_cap(monkeypatch):
    redis, lock = _MemoryRedis(), Lock()

    def locked(*args):
        with lock:
            return redis.request(*args)

    monkeypatch.setattr(kv_client, "_kv_request", locked)
    set_caps(monkeypatch, daily="5", monthly="0.50")
    api = Api(usage=None)

    def attempt(_):
        try:
            call(ModelBudget(lambda: NOW), api)
        except (BudgetRefused, RuntimeError):
            return False
        return True

    with ThreadPoolExecutor(12) as workers:
        sent = sum(workers.map(attempt, range(24)))
    # About $0.162 is reserved per request, so only three can fit.
    assert sent == len(api.sent) and 1 <= sent <= 3
    assert float(ModelBudget(lambda: NOW).usage()["month_committed_usd"]) <= 0.50


def test_failed_settlement_keeps_the_paid_reply_and_the_reservation(
    monkeypatch, budget
):
    working = kv_client._kv_request

    class Cut(Api):
        def answer(self, **body):
            monkeypatch.setattr(kv_client, "_kv_request", Mock(side_effect=OSError))
            return super().answer(**body)

    monkeypatch.setattr("time.sleep", lambda _: None)
    assert call(budget, Cut()).usage is USAGE
    monkeypatch.setattr(kv_client, "_kv_request", working)
    assert float(budget.usage()["committed_usd"]) >= 0.16


def test_client_with_uncontrolled_retries_is_refused(budget):
    client = SimpleNamespace(chat=Mock())
    with pytest.raises(BudgetRefused, match="retries"):
        budget.client(client, "draft").chat.completions.create(**REQUEST)
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("caps", [None, "0.50"])
def test_unknown_client_types_are_metered(monkeypatch, caps):
    """A wrapper or stand-in must not spend just because it is not `OpenAI`."""
    set_caps(monkeypatch, daily=caps)
    client = client_for(reply({"assessments": [ROW]}), reply(DRAFT))
    client.with_options.return_value = client
    result, state, _ = metered_stage(monkeypatch, ["event"], client)
    if caps is None:
        assert result.reason == "budget_refused"
        client.chat.completions.create.assert_not_called()
    else:
        assert result.status == "ready"
        assert sum(r["unsettled"] for r in state["usage"]["stages"].values()) == 2


@pytest.mark.parametrize("real_client", [True, False])
def test_offline_is_refused_where_a_paid_call_is_possible(monkeypatch, real_client):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = Api() if real_client else client_for()
    if not real_client:
        monkeypatch.setenv("OPENAI_API_KEY", "present")
    with pytest.raises(ValueError, match="paid model"):
        editorial_v2.run_editorial_preparation(
            "offline",
            NOW,
            client=client,
            collection_slots=[NOW],
            expected_sources={"primary"},
            clock=lambda: NOW,
            read_delivered_identities=lambda _: set(),
            offline=True,
        )


def test_no_production_module_passes_the_offline_flag():
    root = Path(editorial_v2.__file__).resolve().parents[1]
    modules = [*root.glob("*.py"), *(root / "src").rglob("*.py")]
    assert root / "src" / "editorial_v2.py" in modules
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = getattr(node, "func", None)
            called = getattr(name, "id", getattr(name, "attr", None))
            if isinstance(node, ast.Call) and called in (
                "run_editorial_preparation",
                "partial",
            ):
                # A bare `**options` could carry the flag unseen.
                named = {keyword.arg for keyword in node.keywords}
                targets = {getattr(arg, "id", None) for arg in node.args}
                if called != "partial" or "run_editorial_preparation" in targets:
                    assert not named & {"offline", None}, path
