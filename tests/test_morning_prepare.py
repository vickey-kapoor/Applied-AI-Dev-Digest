"""Exercise collection, preparation and recovery with fakes only. Nothing sends."""

import importlib.util
import json
from unittest.mock import Mock

import pytest

from tests.morning_support import World

STAGES = ("collect", "prepare", "recover")


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def forbidden(*_, **__):
    raise AssertionError("An inactive path reached an outside service")


@pytest.mark.parametrize(
    "value", [None, "", "legacy", "Morning", "morning ", " morning", True]
)
@pytest.mark.parametrize("stage", STAGES)
def test_any_other_switch_value_touches_nothing(world, stage, value):
    world.at(7, 30).redis.request = forbidden
    world.redis.fail = forbidden
    report = world.run(
        stage,
        read_switch=lambda: value,
        archive=Mock(side_effect=forbidden),
        sources=forbidden,
        model_client=forbidden,
        transport=forbidden,
    )
    assert report == {"stage": stage, "status": "sender_inactive"}
    world.post.assert_not_called()


def test_preparation_spends_once_and_never_sends(world):
    from src.morning import healthy

    world.ready()
    assert world.model.chat.completions.create.call_count == 2
    for minute in (2, 30):
        report = world.at(5, minute).run("prepare", model_client=forbidden)
        assert report["status"] == "existing" and healthy(report)
    world.post.assert_not_called()
    assert world.redis.claim(world.day) is None


def test_untrusted_run_is_refused_before_any_work(world):
    report = world.run("collect", trusted=False, sources=forbidden)
    assert report["status"] == "untrusted_invocation"


def test_current_senders_claim_blocks_paid_preparation(world):
    world.at(4, 30).run("collect")
    world.redis.values[f"digest:claim:{world.day}"] = json.dumps(
        {"owner": "current", "status": "delivered", "payload_hash": "x"}
    )
    assert world.at(5).run("prepare", model_client=forbidden)["status"] == "held"


def test_recovery_retries_a_failed_preparation_once(world):
    from src.morning import healthy

    world.at(4, 30).run("collect")
    good = world.model.chat.completions.create.side_effect
    world.model.chat.completions.create.side_effect = ValueError("model down")
    assert world.at(5).run("prepare")["status"] == "failed"
    world.at(6, 30)
    assert world.run("recover")["status"] == "retry_failed"
    world.model.chat.completions.create.side_effect = good
    second = world.at(7, 5).run("recover", model_client=forbidden)
    assert second["status"] == "not_recovered" and not healthy(second)


def test_recovery_prepares_a_missing_brief_and_then_leaves_it_alone(world):
    from src.morning import healthy

    world.at(4, 30).run("collect")
    assert world.at(6, 30).run("recover")["status"] == "completed"
    again = world.at(7, 5).run("recover", model_client=forbidden)
    assert again["status"] == "no_action" and healthy(again)


def test_late_recovery_records_an_unprepared_day_as_missed(world):
    world.at(4, 30).run("collect")
    world.model.chat.completions.create.side_effect = ValueError("model down")
    world.at(5).run("prepare")
    report = world.at(7, 30).run("recover")
    assert report["reason"] == "preparation_failed:assessment_failed"
    row = json.loads(world.archived())["digests"][0]
    assert row["delivery_status"] == "missed"


def test_environment_defaults_are_off_and_stage_scoped(monkeypatch, capsys):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    from src import kv_client, morning

    monkeypatch.setattr(kv_client, "_kv_request", forbidden)
    for stage in STAGES:
        assert morning.main([stage], {}) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "sender_inactive"
    trusted = {
        "GITHUB_REPOSITORY": morning.REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ID": "1",
    }
    assert morning._trusted(trusted)
    for key in trusted:
        assert not morning._trusted({**trusted, key: ""})
    # Missing credentials fail only in the stage that owns them.
    runtime = morning.from_environment(trusted)
    with pytest.raises(KeyError):
        runtime.model_client()


@pytest.mark.parametrize("stage", ["prepare", "recover"])
def test_slow_model_calls_do_not_outlast_the_lease(world, stage):
    """Two calls of five minutes and a half lost the old ten-minute lease."""
    from datetime import timedelta

    world.at(4, 30).run("collect")
    world.at(*((5, 0) if stage == "prepare" else (6, 30)))
    answer = world.model.chat.completions.create.side_effect

    def slow(**request):
        world.now += timedelta(minutes=5, seconds=30)
        return answer(**request)

    world.model.chat.completions.create.side_effect = slow
    assert world.run(stage)["status"] in {"ready", "completed"}


@pytest.mark.parametrize("minutes, calls", [(9.5, 1), (8, 2)])
def test_nothing_is_paid_for_when_the_lease_is_about_to_end(world, minutes, calls):
    """A reply after 07:30 cannot be used, but it would still be billed."""
    from datetime import timedelta

    from src.model_budget import ModelBudget

    world.at(4, 30).run("collect")
    world.at(7, 20)
    create = world.model.chat.completions.create
    answer = create.side_effect

    def slow(**request):
        reply = answer(**request)
        world.now += (
            timedelta(minutes=minutes) if create.call_count == 1 else timedelta()
        )
        return reply

    create.side_effect = slow
    report = world.run("recover")
    assert create.call_count == calls
    assert report["status"] == ("completed" if calls == 2 else "retry_failed")
    # A shorter limit follows once less than one full timeout is left.
    limits = [call.kwargs["timeout"] for call in create.call_args_list]
    assert limits == [180, 120][:calls]
    # The refused request was never reserved against the budget.
    stages = ModelBudget(world.utc).usage()["stages"]
    assert sum(stage["calls"] for stage in stages.values()) == calls


def test_a_brief_nobody_sent_is_closed_after_any_outage(world):
    """The records that show the morning ran are gone by then."""
    world.ready()
    for key in list(world.redis.values):
        if key in world.redis.expiring:
            del world.redis.values[key]
    world.at(5, 1, days=20).run("prepare")
    row = json.loads(world.archived())["digests"][0]
    assert (row["date"], row["delivery_status"]) == ("2026-12-15", "missed")
    assert row["papers_fetched"] == 1
