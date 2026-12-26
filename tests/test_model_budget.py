"""A real client cannot spend without a cap, nor past it. No network is used."""

import ast
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openai import BadRequestError, OpenAI

from src import editorial_v2, kv_client
from src.brief_model import draft_candidate
from src.constants import OPENAI_MODEL_RANKING, OPENAI_MODEL_SUMMARY
from src.prepare_snapshot import PreparationEvidence
from src.shadow_rehearsal import _MemoryRedis
from tests.test_editorial_v2 import DRAFT, ROW, TEXT, URL, client_for, reply, stage
from tests.test_openai_call import bad_request

try:
    from src.model_budget import PRICES, BudgetRefused, ModelBudget
except ModuleNotFoundError:
    # The suite must still collect, and then fail, on a revision without a meter.
    class ModelBudget(Exception):
        """Accept a clock and offer nothing."""

    BudgetRefused, PRICES = ModelBudget, {}

DAILY_ENV = "DIGEST_DAILY_MODEL_BUDGET_USD"
MONTHLY_ENV = "DIGEST_MONTHLY_MODEL_BUDGET_USD"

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
    result, state, _ = stage(monkeypatch, ["event"], api)
    assert (result.status, result.reason) == ("failed", "budget_refused")
    assert api.sent == [] and "payload" not in state


def test_prepared_record_reports_usage_by_stage_and_model(monkeypatch):
    set_caps(monkeypatch)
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


def prepare(monkeypatch, client, **options):
    """Run the shared stage with extra options at the entry point."""
    real = editorial_v2.run_editorial_preparation
    with monkeypatch.context() as patch:
        patch.setattr(
            editorial_v2, "run_editorial_preparation", partial(real, **options)
        )
        result, state, _ = stage(patch, ["event"], client)
    return result, state


def stand_in():
    client = client_for(reply({"assessments": [ROW]}), reply(DRAFT))
    client.with_options.return_value = client
    return client


@pytest.mark.parametrize("trigger", ["require_budget", "api_key"])
def test_unrecognised_client_is_metered(monkeypatch, trigger):
    """A wrapper must not spend just because it is not an `OpenAI` instance."""
    options = {}
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if trigger == "require_budget":
        options["require_budget"] = True
    else:
        monkeypatch.setenv("OPENAI_API_KEY", "present")
    set_caps(monkeypatch, monthly=None)
    client = stand_in()
    result, state = prepare(monkeypatch, client, **options)
    assert result.reason == "budget_refused" and "payload" not in state
    client.chat.completions.create.assert_not_called()

    set_caps(monkeypatch)
    result, state = prepare(monkeypatch, stand_in(), **options)
    assert result.status == "ready"
    assert sum(row["unsettled"] for row in state["usage"]["stages"].values()) == 2


def test_stand_in_without_a_key_runs_unmetered(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    set_caps(monkeypatch, daily=None, monthly=None)
    result, state = prepare(monkeypatch, stand_in())
    assert result.status == "ready" and "usage" not in state


ENTRY = "run_editorial_preparation"


def unbudgeted_uses(source):
    """Lines that use the entry point without a literal require_budget=True."""
    tree = ast.parse(source)
    approved = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and any(
            keyword.arg == "require_budget"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in node.keywords
        )
    }
    lines = []
    for node in ast.walk(tree):
        # A renamed import, a getattr string or a bare reference could hide a call.
        hidden = isinstance(node, ast.alias) and node.name == ENTRY and node.asname
        text = isinstance(node, ast.Constant) and node.value == ENTRY
        named = ENTRY in (getattr(node, "id", None), getattr(node, "attr", None))
        if hidden or text or (named and id(node) not in approved):
            lines.append(node.lineno)
    return lines


def test_every_production_call_requires_a_budget():
    root = Path(editorial_v2.__file__).resolve().parents[1]
    modules = [*root.glob("*.py"), *(root / "src").rglob("*.py")]
    assert root / "src" / "editorial_v2.py" in modules
    found = {str(p): unbudgeted_uses(p.read_text(encoding="utf-8")) for p in modules}
    assert not {path: lines for path, lines in found.items() if lines}


@pytest.mark.parametrize(
    "source, allowed",
    [
        (f"{ENTRY}(client=c, require_budget=True)", True),
        (f"v2.{ENTRY}(client=c, require_budget=True)", True),
        (f"{ENTRY}(client=c)", False),
        (f"v2.{ENTRY}(client=c, require_budget=False)", False),
        (f"{ENTRY}(client=c, require_budget=flag)", False),
        (f"{ENTRY}(client=c, **options)", False),
        (f"partial({ENTRY}, client=c)", False),
        (f"from src.editorial_v2 import {ENTRY} as run", False),
        (f"getattr(v2, '{ENTRY}')(client=c)", False),
    ],
)
def test_call_site_check_detects_omissions(source, allowed):
    assert (unbudgeted_uses(source) == []) is allowed


# The owner's approved production values, documented in docs/EDITORIAL_V2.md.
APPROVED = {"daily": "0.70", "monthly": "7.00"}
# Output tokens per candidate in the recorded shadow runs: the expected high, and
# the most possible when every draft token is counted as assessment output.
EXPECTED_TOKENS, OBSERVED_CEILING = 391, 758


class DayApi(Api):
    """Answer full-length requests with shadow-run usage. One may time out."""

    def __init__(self, per_candidate, timeout_at=None):
        super().__init__()
        self.per_candidate = per_candidate
        self.timeout_at = timeout_at

    def answer(self, **body):
        if len(self.sent) == self.timeout_at:
            self.sent.append(body)
            raise TimeoutError
        assessing = body["model"] == OPENAI_MODEL_RANKING
        count = len(re.findall(r'"index": \d+', body["messages"][0]["content"]))
        self.usage = SimpleNamespace(
            prompt_tokens=1_000 + 430 * count if assessing else 1_900,
            completion_tokens=self.per_candidate * count if assessing else 1_200,
        )
        return super().answer(**body)


def full_attempt(budget, api):
    """Every paid request of one attempt at the limit, with both drafts."""
    text = (TEXT + " ") * 400
    pool = tuple(
        PreparationEvidence(f"{n:064x}", f"{URL}/{n}", NOW, text, f"event-{n}")
        for n in range(editorial_v2.ASSESSMENT_LIMIT)
    )
    editorial_v2.assess_in_batches(budget.client(api, "assessment"), pool)
    for source in pool[:2]:
        draft_candidate(budget.client(api, "draft"), source, v2=True)


@pytest.mark.parametrize("timeout_at", range(4))
def test_approved_caps_fit_a_full_day_with_a_retry_after_a_timeout(
    budget, monkeypatch, timeout_at
):
    assert editorial_v2.ASSESSMENT_LIMIT == 25
    set_caps(monkeypatch, **APPROVED)
    api = DayApi(OBSERVED_CEILING, timeout_at)
    with pytest.raises(TimeoutError):
        full_attempt(budget, api)
    full_attempt(budget, api)
    assert len(api.sent) == timeout_at + 1 + 4


def test_approved_monthly_cap_fits_that_retry_after_a_month_of_full_days(
    budget, monkeypatch
):
    set_caps(monkeypatch, **APPROVED)
    start = datetime(2026, 12, 1, 11, tzinfo=timezone.utc)
    for day in range(30):
        moment = start + timedelta(days=day)
        full_attempt(ModelBudget(lambda: moment), DayApi(EXPECTED_TOKENS))
    last = ModelBudget(lambda: start + timedelta(days=30))
    api = DayApi(OBSERVED_CEILING, timeout_at=1)
    with pytest.raises(TimeoutError):
        full_attempt(last, api)
    full_attempt(last, api)
    assert float(last.usage()["month_committed_usd"]) <= 7


def test_approved_values_are_documented_but_never_defaults():
    root = Path(editorial_v2.__file__).resolve().parents[1]
    guide = (root / "docs/EDITORIAL_V2.md").read_text(encoding="utf-8")
    assert f"{DAILY_ENV}={APPROVED['daily']}\n" in guide
    assert f"{MONTHLY_ENV}={APPROVED['monthly']}\n" in guide
    source = (root / "src/model_budget.py").read_text(encoding="utf-8")
    assert not any(amount in source for amount in APPROVED.values())
