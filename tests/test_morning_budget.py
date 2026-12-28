"""The morning path pays only while preparing, and only inside both caps."""

import importlib.util
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from openai import OpenAI

from tests.morning_support import World

CAPS = ("DIGEST_DAILY_MODEL_BUDGET_USD", "DIGEST_MONTHLY_MODEL_BUDGET_USD")


class Client(OpenAI):
    """A real client type whose requests go to the fake model."""

    def __init__(self, model):
        super().__init__(api_key="offline")
        self.chat = SimpleNamespace(completions=model.chat.completions)

    def with_options(self, **_):
        return self


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


@pytest.mark.parametrize("missing", CAPS)
def test_missing_cap_is_reported_and_never_becomes_a_quiet_day(
    world, monkeypatch, missing
):
    from src.morning import NAMESPACE, healthy
    from src.preparation_state import read_preparation

    monkeypatch.delenv(missing)
    paid = {"model_client": lambda: Client(world.model)}
    world.run("collect")
    prepared = world.at(5).run("prepare", **paid)
    assert (prepared["status"], prepared["reason"]) == ("failed", "budget_refused")
    recovered = world.at(6, 30).run("recover", **paid)
    assert recovered["reason"] == "budget_refused"
    assert not healthy(prepared) and not healthy(recovered)
    assert read_preparation(NAMESPACE, world.day)["status"] == "failed"
    world.model.chat.completions.create.assert_not_called()

    report = world.at(7, 30).run("recover")
    assert report["status"] == "missed"
    assert report["reason"] == "preparation_failed:budget_refused"
    row = json.loads(world.archived())["digests"][0]
    assert row["delivery_status"] == "missed" and not world.archived(
        "abstentions.jsonl"
    )
    world.post.assert_not_called()


def test_real_client_is_metered_when_both_caps_are_set(world):
    from src.morning import NAMESPACE
    from src.preparation_state import read_preparation

    world.run("collect")
    report = world.at(5).run("prepare", model_client=lambda: Client(world.model))
    assert report["status"] == "ready"
    assert float(read_preparation(NAMESPACE, world.day)["usage"]["committed_usd"]) > 0


def test_collection_cannot_obtain_a_paid_client(world, monkeypatch):
    from src import morning

    received = []
    monkeypatch.setitem(
        morning.STAGES, "collect", lambda runtime: received.append(runtime) or {}
    )
    world.run("collect")
    with pytest.raises(RuntimeError):
        received[0].model_client()


def test_production_roster_and_budget_requirement(monkeypatch):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    from src import morning, morning_prepare
    from src.fetchers.expanded_registry import morning_adapters

    runtime = morning.from_environment({})
    assert set(runtime.sources()) == set(morning_adapters())
    received = {}

    def capture(*_, **kwargs):
        received.update(kwargs)
        return SimpleNamespace(status="failed", reason="budget_refused")

    monkeypatch.setattr(morning_prepare, "run_editorial_preparation", capture)
    monkeypatch.setattr(morning_prepare, "remember_open_day", lambda *_: None)
    runtime = replace(runtime, model_client=lambda: None)
    now = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
    morning_prepare._run_preparation(
        runtime, now, {"source": None}, timedelta(minutes=1)
    )
    assert received["require_budget"] is True
    assert received["request_timeout"] == morning_prepare.MODEL_TIMEOUT_SECONDS
