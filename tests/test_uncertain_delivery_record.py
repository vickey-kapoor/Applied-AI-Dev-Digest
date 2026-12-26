"""Keep the strongest known outcome when a send does not end cleanly.

Telegram may accept a message and the Redis status write then fail, or the
reply may leave acceptance unknown. main.py exits nonzero in both cases, and
the workflow used to skip publishing, so the only durable evidence was a lock
that expires after two days.
"""

import json
import runpy
import sys
from unittest.mock import patch

import pytest

import main
from src import json_exporter
from src.telegram_sender import PreDeliveryError
from tests.test_live_ledger_durability import World, pytestmark  # noqa: F401

ENDINGS = {
    # delivery_status, telegram_sent
    "unconfirmed": ("delivered", True),
    "ambiguous": ("ambiguous_delivery", False),
    "rejected": ("failed", False),
}

PIPELINE = """
import json, os, pathlib, sys
from src.schedule_guard import now_local
world = pathlib.Path(os.environ["WORLD"])
with open(world / "ranked", "a") as f:
    f.write("x")
status, sent = {endings}[os.environ["OUTCOME"]]
if status != "failed":
    (world / "lock").touch()
path = pathlib.Path("data/digests.json")
data = json.loads(path.read_text())
data["digests"].insert(0, {{"local_date": now_local().date().isoformat(),
    "workflow_run_id": os.environ["GITHUB_RUN_ID"], "telegram_sent": sent,
    "delivery_status": status}})
path.write_text(json.dumps(data, indent=2))
sys.exit(1)
"""


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    (tmp_path / "pipeline.py").write_text(PIPELINE.format(endings=ENDINGS))
    return world


def _published(world):
    from tests.test_live_ledger_durability import _git

    ledger = json.loads(_git(world.origin, "show", "main:data/digests.json"))
    return [(d["delivery_status"], d["telegram_sent"]) for d in ledger["digests"]]


@pytest.mark.parametrize("ending", ["unconfirmed", "ambiguous"])
def test_an_unclean_send_is_published_and_the_run_stays_red(world, ending):
    assert world.run("1", ending) is not None
    assert _published(world) == [ENDINGS[ending]]


@pytest.mark.parametrize("ending", ["unconfirmed", "ambiguous"])
def test_the_day_stays_closed_after_the_lock_expires(world, ending):
    world.run("1", ending)
    (world.path / "lock").unlink()
    assert world.run("2", ending) is None
    assert world.count("ranked") == 1


def test_a_proven_failure_publishes_nothing_and_can_be_retried(world):
    """Control: operational failures keep their retry."""
    assert world.run("1", "rejected") == "Send the daily digest"
    assert _published(world) == []
    assert world.run("2", "rejected") == "Send the daily digest"
    assert world.count("ranked") == 2


@pytest.fixture
def pipeline(env_vars, monkeypatch, tmp_path, sample_paper_with_summary):
    """main.main() with a real ledger file and a faked network."""
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.delenv("DIGEST_ACTIVE_SENDER", raising=False)
    item = {**sample_paper_with_summary, "grounding_passed": True, "article_text": "x"}
    with (
        patch("main.fetch_all", return_value=[item]),
        patch("main.get_last_fetch_health", return_value={}),
        patch("main.attach_article_text", side_effect=lambda items: items),
        patch("main.rank_news_ranked", side_effect=lambda items, _key: items),
        patch("main.get_last_ranking_outcome", return_value=("ok", "")),
        patch("main.summarize_release", return_value=item) as summarize,
        patch("main.send_telegram_message") as send,
    ):
        yield send, summarize, tmp_path / "digests.json"


def _run_main():
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 1


def test_an_uncertain_send_is_never_recorded_as_delivered(pipeline):
    send, _, ledger = pipeline
    send.side_effect = TimeoutError()
    _run_main()
    (record,) = json.loads(ledger.read_text())["digests"]
    assert record["delivery_status"] == "ambiguous_delivery"
    assert record["telegram_sent"] is False


def test_a_later_day_does_not_pick_the_uncertain_story_again(pipeline, monkeypatch):
    """The reader may already have it, so it counts as used."""
    send, summarize, ledger = pipeline
    send.side_effect = TimeoutError()
    _run_main()
    data = json.loads(ledger.read_text())
    data["digests"][0].update(local_date="2026-01-01", date="2026-01-01")
    ledger.write_text(json.dumps(data))
    summarize.reset_mock()
    main.main()
    summarize.assert_not_called()
    send.assert_called_once()


def test_a_rejected_story_stays_available(pipeline):
    """Control: non-delivery was proven, so the story may be used."""
    send, _, _ = pipeline
    send.side_effect = PreDeliveryError("rejected")
    _run_main()
    assert json_exporter.get_sent_top_paper_ids() == set()


@pytest.mark.parametrize(
    "entry, expected",
    [
        ({"telegram_sent": True, "delivery_status": "delivered"}, True),
        ({"telegram_sent": False, "delivery_status": "ambiguous_delivery"}, True),
        ({"telegram_sent": False, "delivery_status": "failed"}, False),
        ({"telegram_sent": False, "delivery_status": "skipped"}, False),
    ],
)
def test_only_this_runs_terminal_record_is_publishable(
    monkeypatch, tmp_path, entry, expected
):
    # Imported here so a missing module fails the test instead of collection.
    from src.terminal_record import recorded

    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
    ledger = {"digests": [{**entry, "workflow_run_id": "42"}]}
    (tmp_path / "digests.json").write_text(json.dumps(ledger))
    assert recorded("42") is expected
    assert recorded("41") is False
    assert recorded("") is False


@pytest.mark.parametrize("run_id, code", [("42", 0), ("41", 1)])
def test_the_command_reports_the_answer_as_its_exit_code(
    monkeypatch, tmp_path, run_id, code
):
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", run_id)
    ledger = {"digests": [{"workflow_run_id": "42", "telegram_sent": True}]}
    (tmp_path / "digests.json").write_text(json.dumps(ledger))
    monkeypatch.delitem(sys.modules, "src.terminal_record", raising=False)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("src.terminal_record", run_name="__main__")
    assert stopped.value.code == code
