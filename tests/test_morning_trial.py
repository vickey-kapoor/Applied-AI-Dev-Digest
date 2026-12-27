"""A trial morning shows the brief and leaves every live record alone."""

import json
import re
from pathlib import Path

import pytest

from tests.morning_support import World

ON = {"DIGEST_MORNING_TRIAL": "on", "SHADOW_REDIS_EXPECTED_IDENTITY": "rehearsal"}
WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/morning-trial.yml"


@pytest.fixture
def world(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path)
    world.redis.values["digest-shadow-v1:readiness:identity"] = "rehearsal"
    world.before = world.git("rev-parse", "digest-state")
    return world


def trial(world, stage, env=ON, **changes):
    from src.morning_trial import run

    return run(stage, world.runtime(**changes), env)


def untouched(world):
    """No send, claim, archive write or production record."""
    from src.collection_store import _hash
    from src.morning import NAMESPACE

    world.post.assert_not_called()
    assert world.git("rev-parse", "digest-state") == world.before
    assert not [
        key
        for key in world.redis.values
        if key.startswith("digest:claim:") or _hash(NAMESPACE) in key
    ]


def test_trial_prepares_a_reviewable_brief_while_noon_is_selected(world):
    from src.morning import healthy

    assert trial(world, "collect")["status"] == "confirmed"
    report = trial(world.at(5), "prepare")
    assert report["status"] == "ready" and healthy(report)
    assert "Compare duplicate calls" in report["brief"]
    recovered = trial(world.at(6, 30), "recover")
    assert recovered["status"] == "no_action"
    assert recovered["brief"] == report["brief"]
    untouched(world)
    # Only the production path keeps records that never expire.
    assert not [key for key in world.redis.values if key.startswith("archive:")]


def test_failed_trial_is_retried_and_never_closes_the_day(world):
    from src.morning import healthy

    working = world.model.chat.completions.create.side_effect
    world.model.chat.completions.create.side_effect = ValueError("model down")
    trial(world, "collect")
    failed = trial(world.at(5), "prepare")
    assert failed["status"] == "failed" and "brief" not in failed
    late = trial(world.at(7, 30), "recover")
    assert late["status"] == "observed" and not healthy(late)
    world.model.chat.completions.create.side_effect = working
    assert trial(world.at(6, 30), "recover")["status"] == "completed"
    untouched(world)


@pytest.mark.parametrize(
    "env, status",
    [
        ({}, "trial_inactive"),
        ({**ON, "DIGEST_MORNING_TRIAL": "true"}, "trial_inactive"),
        ({**ON, "DIGEST_ACTIVE_SENDER": "morning"}, "trial_inactive"),
        ({"DIGEST_MORNING_TRIAL": "on"}, "not_the_rehearsal_store"),
        ({**ON, "SHADOW_REDIS_EXPECTED_IDENTITY": "x"}, "not_the_rehearsal_store"),
    ],
    ids=["unset", "other-value", "morning-is-live", "no-marker", "wrong-store"],
)
def test_trial_refuses_before_any_work(world, env, status):
    assert trial(world, "collect", env)["status"] == status
    world.fetches.assert_not_called()
    untouched(world)


def test_trial_refuses_foreign_invocations_and_a_telegram_credential(world):
    assert trial(world, "prepare", trusted=False)["status"] == "untrusted_invocation"
    report = trial(world, "prepare", credentials=frozenset({"TELEGRAM_BOT_TOKEN"}))
    assert report["status"] == "unexpected_credentials"
    world.fetches.assert_not_called()


def test_trial_is_refused_once_its_months_are_over(world):
    world.at(4, 30, days=60)
    assert trial(world, "prepare")["status"] == "trial_month_closed"
    world.fetches.assert_not_called()


def test_trial_cannot_obtain_a_sender(world, monkeypatch):
    from src import morning_trial

    received = []
    monkeypatch.setitem(
        morning_trial.STAGES, "collect", lambda runtime: received.append(runtime) or {}
    )
    trial(world, "collect")
    with pytest.raises(RuntimeError):
        received[0].transport()


def test_command_prints_the_brief_after_the_report(world, monkeypatch, capsys):
    from src import morning_trial

    trial(world, "collect")
    world.at(5)
    monkeypatch.setattr(morning_trial, "from_environment", lambda _: world.runtime())
    assert morning_trial.main(["prepare"], ON) == 0
    first, _, rest = capsys.readouterr().out.partition("\n")
    assert json.loads(first)["status"] == "ready" and "brief" not in json.loads(first)
    assert "Compare duplicate calls" in rest

    def broken(_):
        raise ValueError("private detail")

    monkeypatch.setattr(morning_trial, "from_environment", broken)
    assert morning_trial.main(["prepare"], ON) == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": "ValueError",
        "stage": "prepare",
        "status": "unavailable",
    }


def test_trial_workflow_cannot_send_or_write():
    assert WORKFLOW.is_file(), "The trial workflow is required"
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "TELEGRAM" not in text and "secrets.KV_REST_" not in text
    assert "contents: write" not in text and "GH_TOKEN" not in text
    assert not re.search(
        r"^\s*(schedule|push|pull_request\w*|workflow_run):", text, re.M
    )
    gates = re.findall(r"^    if: (.+)$", text, re.M)
    assert len(gates) == len(re.findall(r"^    runs-on:", text, re.M)) == 2
    for gate in gates:
        assert gate.startswith(
            "vars.DIGEST_MORNING_TRIAL == 'on' && vars.DIGEST_ACTIVE_SENDER != 'morning'"
            " && github.ref == 'refs/heads/main' && "
        )
    collect = text.partition("\n  prepare:\n")[0]
    assert "OPENAI_API_KEY" not in collect
