"""Each day's record keeps the pick's title, link and reason for later review."""

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import main
from src import json_exporter
from src.digest_archive import ledger
from src.news_ranker import rank_news_ranked

FIRST = {"title": "Lab ships a\n smaller model", "url": "https://example.com/first"}
SECOND = {"title": "Tool adds tracing", "url": "https://example.com/second"}
VERDICT = {
    "keep": [
        {"index": 1, "line": "Runs on one GPU"},
        {"index": 2, "line": "Traces every tool call"},
    ],
    "reject": [],
    "reason": "Teams can host it  themselves",
}


@pytest.fixture
def records(tmp_path, monkeypatch):
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
    return lambda: json.loads((tmp_path / "digests.json").read_text())["digests"]


def _rank(verdict, monkeypatch, items=(FIRST, SECOND)):
    reply = Mock(message=Mock(content=json.dumps(verdict)), finish_reason="stop")
    monkeypatch.setattr(
        "src.news_ranker._call_openai_ranking", lambda *a, **k: Mock(choices=[reply])
    )
    return rank_news_ranked([dict(item) for item in items], "key")


def _digest(monkeypatch, *outcomes):
    """Run the digest with a fixed ranking and one summary outcome per candidate."""
    ranked = _rank(VERDICT, monkeypatch)
    summaries = [
        {**item, "grounding_passed": passed, "grounding_status": status}
        for item, (passed, status) in zip(ranked, outcomes)
    ]
    with (
        patch("main.fetch_all", return_value=[FIRST, SECOND]),
        patch("main.attach_article_text", side_effect=lambda items: items),
        patch("main.fetch_article_with_provenance", return_value=("", "none")),
        patch("main.rank_news_ranked", return_value=ranked),
        patch("main.summarize_release", side_effect=summaries),
        patch("main.format_digest_message", return_value="formatted"),
        patch("main.send_telegram_message"),
    ):
        main.main()


def test_the_record_keeps_title_link_and_reason(records, env_vars, monkeypatch):
    _digest(monkeypatch, (True, "deterministic_checks_passed"))

    (row,) = records()
    assert row["telegram_sent"] is True
    assert row["top_title"] == "Lab ships a smaller model"
    assert row["top_url"] == FIRST["url"]
    assert row["pick_reason"] == "Teams can host it themselves"


def test_a_second_choice_keeps_its_own_reason(records, env_vars, monkeypatch):
    """The verdict's reason is about the first choice, which was not sent."""
    _digest(
        monkeypatch, (False, "failed_grounding"), (True, "deterministic_checks_passed")
    )

    (row,) = records()
    assert row["top_title"] == SECOND["title"]
    assert row["top_url"] == SECOND["url"]
    assert row["pick_reason"] == "Traces every tool call"


def test_a_quiet_day_describes_no_pick(records, env_vars, monkeypatch):
    _digest(monkeypatch, (False, "failed_grounding"), (False, "failed_grounding"))

    (row,) = records()
    assert row["delivery_status"] == "skipped"
    assert not {"top_title", "top_url", "pick_reason"} & row.keys()


def test_a_second_run_replaces_or_clears_the_earlier_pick(records):
    pick = {**FIRST, "pick_reason": "Teams can host it"}
    json_exporter.export_digest("first", 2, delivery_status="failed", top_item=pick)
    json_exporter.export_digest("second", 2, delivery_status="failed", top_item=SECOND)
    (row,) = records()
    assert (row["top_title"], row["top_url"]) == (SECOND["title"], SECOND["url"])
    assert "pick_reason" not in row

    json_exporter.export_digest(
        "", 2, delivery_status="skipped", abstention_reason="quiet"
    )
    assert not {"top_title", "top_url", "pick_reason"} & records()[0].keys()


def test_long_or_missing_text_stays_bounded(records):
    item = {"title": "x" * 5000, "url": None, "headline_note": "  "}
    json_exporter.export_digest("id", 1, top_item=item)
    (row,) = records()
    assert row["top_title"] == "x" * 1000
    assert not {"top_url", "pick_reason"} & row.keys()


@pytest.mark.parametrize("reason", [None, "", "  "])
def test_ranking_without_a_reason_adds_none(reason, monkeypatch):
    verdict = {key: value for key, value in VERDICT.items() if key != "reason"}
    if reason is not None:
        verdict["reason"] = reason
    ranked = _rank(verdict, monkeypatch)
    assert [item["headline_note"] for item in ranked] == [
        "Runs on one GPU",
        "Traces every tool call",
    ]
    assert not any("pick_reason" in item for item in ranked)


def test_the_saved_fields_pass_the_ledger_and_publication_checks(records, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "quality"))
    monkeypatch.delitem(sys.modules, "publication", raising=False)
    import publication

    json_exporter.export_digest(
        "id", 1, True, "7", "delivered", top_item={**FIRST, "pick_reason": "Useful"}
    )
    raw = json.dumps({"digests": records()}).encode()
    assert ledger(raw)[0]["pick_reason"] == "Useful"
    publication.validate(
        ["data/digests.json"],
        json.loads(raw),
        {"last_daily_date": "2026-12-27", "last_daily_at": "x"},
        "7",
    )
