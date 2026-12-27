"""DIGEST_ACTIVE_SENDER decides whether the legacy sender may act at all."""

import re
from pathlib import Path
from unittest.mock import patch

import pytest

import main

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/daily-news.yml"


@pytest.fixture
def pipeline(env_vars, sample_paper_with_summary):
    """Drive main.main() to the send with every paid or external call faked."""
    item = {**sample_paper_with_summary, "grounding_passed": True, "article_text": "x"}
    with (
        patch("main.fetch_all", return_value=[item]) as fetch,
        patch("main.get_last_fetch_health", return_value={}),
        patch("main.get_sent_top_paper_ids", return_value=set()),
        patch("main.attach_article_text", side_effect=lambda items: items),
        patch("main.rank_news_ranked", return_value=[item]),
        patch("main.get_last_ranking_outcome", return_value=("ok", "")),
        patch("main.summarize_release", return_value=item) as summarize,
        patch("main.send_telegram_message") as send,
        patch("main.export_digest", return_value=True) as export,
        patch("main.acquire_sending_claim", wraps=main.acquire_sending_claim) as claim,
    ):
        yield {
            "fetch": fetch,
            "summarize": summarize,
            "send": send,
            "export": export,
            "claim": claim,
            "item": item,
        }


@pytest.mark.parametrize("value", [None, "", "legacy"])
def test_the_legacy_sender_runs_when_unset_or_selected(pipeline, monkeypatch, value):
    monkeypatch.delenv("DIGEST_ACTIVE_SENDER", raising=False)
    if value is not None:
        monkeypatch.setenv("DIGEST_ACTIVE_SENDER", value)
    main.main()
    pipeline["send"].assert_called_once()


@pytest.mark.parametrize("value", ["morning", "none", "Legacy", " legacy", " "])
def test_any_other_value_stops_before_spending(pipeline, monkeypatch, value):
    monkeypatch.setenv("DIGEST_ACTIVE_SENDER", value)
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 1, "a zero exit would mark the day as run"
    for call in ("fetch", "summarize", "claim", "send", "export"):
        pipeline[call].assert_not_called()


def test_the_switch_is_read_again_right_before_the_claim(pipeline, monkeypatch):
    monkeypatch.setenv("DIGEST_ACTIVE_SENDER", "legacy")

    def switch_while_summarizing(*_args):
        monkeypatch.setenv("DIGEST_ACTIVE_SENDER", "morning")
        return pipeline["item"]

    pipeline["summarize"].side_effect = switch_while_summarizing
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 1
    pipeline["claim"].assert_not_called()
    pipeline["send"].assert_not_called()


def test_the_workflow_skips_the_job_and_passes_the_value_to_the_send():
    text = WORKFLOW.read_text(encoding="utf-8")
    job = text[text.index("  send-news:") : text.index("    steps:")]
    condition = re.search(r"\n    if: (.+)", job)
    assert condition, "the job must be skipped for another sender"
    assert condition.group(1) == (
        "github.ref == 'refs/heads/main' && (vars.DIGEST_ACTIVE_SENDER == '' "
        "|| vars.DIGEST_ACTIVE_SENDER == 'legacy')"
    )
    send = text[text.index("- name: Send the daily digest") :]
    send = send[: send.index("python main.py")]
    assert "DIGEST_ACTIVE_SENDER: ${{ vars.DIGEST_ACTIVE_SENDER }}" in send
