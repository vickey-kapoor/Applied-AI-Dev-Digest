"""The current sender stays out of every day that belongs to the morning path."""

import json
from unittest.mock import Mock

import pytest
import requests

import main
from src import json_exporter
from src.constants import OPENAI_CHANGELOG_URL
from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path)
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "digests.json").write_bytes(world.legacy.read_bytes())
    for name in ("OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    monkeypatch.setattr(main, "now_local", lambda: world.now)
    return world


def current_sender(world, monkeypatch, switch):
    """Run main.py with a story it would send. Report how far it got."""
    if switch is None:
        monkeypatch.delenv("DIGEST_ACTIVE_SENDER", raising=False)
    else:
        monkeypatch.setenv("DIGEST_ACTIVE_SENDER", switch)
    item = {
        "url": OPENAI_CHANGELOG_URL,
        "identity": world.topic,
        "title": "T",
        "grounding_passed": True,
        "article_text": "x",
    }
    calls = {
        "fetch_all": Mock(return_value=[item]),
        "attach_article_text": Mock(side_effect=lambda items: items),
        "rank_news_ranked": Mock(side_effect=lambda items, _: items),
        "get_last_ranking_outcome": Mock(return_value=("ok", "")),
        "summarize_release": Mock(side_effect=lambda value, _: value),
        "format_digest_message": Mock(return_value="message"),
        "send_telegram_message": Mock(),
        "acquire_sending_claim": Mock(side_effect=main.acquire_sending_claim),
    }
    for name, mock in calls.items():
        monkeypatch.setattr(main, name, mock)
    code = 0
    try:
        main.main()
    except SystemExit as stop:
        code = stop.code
    return code, calls


def finish_morning(world, outcome):
    if outcome == "skipped":
        world.assessment.update(exclusion="routine-bump")
        world.at(4, 30).run("collect")
        world.at(5).run("prepare")
        assert world.at(7, 30).run("deliver")["status"] == "skipped"
    elif outcome == "missed":
        world.ready()
        assert world.at(8, 5).run("deliver")["status"] == "missed"
    else:
        world.ready()
        if outcome == "uncertain":
            world.post.side_effect = requests.ReadTimeout("late")
        world.run("deliver")
        world.post.assert_called_once()


def lose_claims(world):
    for key in list(world.redis.values):
        if key.startswith("digest:claim:"):
            del world.redis.values[key]


@pytest.mark.parametrize("lost", [False, True], ids=["claimed", "claim-lost"])
@pytest.mark.parametrize("outcome", ["sent", "uncertain", "skipped", "missed"])
def test_current_sender_is_refused_before_the_claim(world, monkeypatch, outcome, lost):
    finish_morning(world, outcome)
    if lost:
        lose_claims(world)
    before = dict(world.redis.values)
    world.at(12)
    code, calls = current_sender(world, monkeypatch, "morning")
    assert code == 1
    for mock in calls.values():
        mock.assert_not_called()
    assert world.redis.values == before


@pytest.mark.parametrize("switch", [None, "", "legacy"])
def test_selected_current_sender_still_sends_on_a_free_day(world, monkeypatch, switch):
    """Control: the refusals above come from the switch, not from the setup."""
    world.at(12)
    _, calls = current_sender(world, monkeypatch, switch)
    calls["send_telegram_message"].assert_called_once()


@pytest.mark.parametrize("days", [0, 1], ids=["same-day", "next-day"])
@pytest.mark.parametrize("outcome", ["sent", "uncertain"])
def test_exported_ledger_protects_a_rollback_without_redis(
    world, monkeypatch, tmp_path, capsys, outcome, days
):
    from src import rollback_ledger

    finish_morning(world, outcome)
    output = tmp_path / "merged.json"
    code = rollback_ledger.main(
        [
            *("--repo", str(world.remote), "--state-ref", "refs/heads/digest-state"),
            *("--ledger", str(world.legacy), "--output", str(output)),
        ]
    )
    assert code == (2 if outcome == "uncertain" else 0)
    capsys.readouterr()
    (tmp_path / "data" / "digests.json").write_bytes(output.read_bytes())
    lose_claims(world)
    world.at(12, days=days)
    _, calls = current_sender(world, monkeypatch, "legacy")
    calls["send_telegram_message"].assert_not_called()
    calls["acquire_sending_claim"].assert_not_called()
    rows = json.loads((tmp_path / "data" / "digests.json").read_text())["digests"]
    assert any(row["date"] == str(world.start.date()) for row in rows)
