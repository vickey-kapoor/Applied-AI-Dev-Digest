"""Archive rows explain which policy chose a brief and what a quiet day covered."""

import importlib.util
import json

import pytest

from src.digest_archive import QUIET, append_day, bootstrap
from tests.morning_support import OLD_ROW, World

SKIPPED = {
    "date": "2026-12-15",
    "local_date": "2026-12-15",
    "run_at": "2026-12-15T11:00:00+00:00",
    "workflow_run_id": "101",
    "papers_fetched": 0,
    "top_paper_id": "",
    "telegram_sent": False,
    "delivery_status": "skipped",
    "abstention_reason": "no_verified_candidate",
}


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    return World(monkeypatch, tmp_path)


def test_quiet_day_records_the_coverage_of_every_source(world):
    from src.constants import OPENAI_CHANGELOG_SOURCE

    world.assessment.update(exclusion="routine-bump")
    world.at(4, 30).run("collect")
    world.at(5).run("prepare")
    world.at(7, 30).run("deliver")
    row = json.loads(world.archived("abstentions.jsonl"))
    assert row["coverage"] == {OPENAI_CHANGELOG_SOURCE: "confirmed"}
    assert row["abstention_reason"] == "no_verified_candidate"


def test_delivered_brief_records_its_policy_version(world):
    from src.editorial_scope import VERSION

    world.ready().run("deliver")
    row = json.loads(world.archived("digest_history.jsonl"))
    assert row["policy_version"] == VERSION


def test_recovery_reconciles_pending_archive_work_without_sending(world, monkeypatch):
    from src import morning_archive
    from src.morning import NAMESPACE
    from src.pending_archive import pending_archive_events

    def unavailable(*_, **__):
        raise OSError("Archive unavailable")

    world.ready()
    with monkeypatch.context() as patch:
        patch.setattr(morning_archive.archive_batch, "replay_day", unavailable)
        assert world.run("deliver")["archive_settled"] is False
    assert len(pending_archive_events(NAMESPACE, world.day)) == 2
    report = world.at(7, 50).run("recover", transport=unavailable)
    assert report["status"] == "archived"
    assert not pending_archive_events(NAMESPACE, world.day)
    world.post.assert_called_once()


@pytest.mark.parametrize(
    "detail",
    [
        {"coverage": {}},
        {"coverage": {"source": ""}},
        {"coverage": {"source": 1}},
        {"coverage": ["source"]},
        {"coverage": {"source": "confirmed"}, "extra": "text"},
    ],
)
def test_malformed_coverage_is_refused(detail):
    files = bootstrap(json.dumps({"digests": [OLD_ROW]}).encode())
    with pytest.raises(ValueError):
        append_day(files, entry=SKIPPED, candidates=[], detail=detail)


def test_quiet_rows_without_coverage_remain_valid():
    """Supported control: records written before coverage existed still replay."""
    files = bootstrap(json.dumps({"digests": [OLD_ROW]}).encode())
    updated = append_day(files, entry=SKIPPED, candidates=[])
    assert "coverage" not in json.loads(updated[QUIET])
    assert append_day(updated, entry=SKIPPED, candidates=[]) == updated
