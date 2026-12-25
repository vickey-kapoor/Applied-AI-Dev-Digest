"""Offline regressions for the PR 84 review. No network or real delivery state."""
from datetime import datetime
import json
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from src import digest_claim as claims, json_exporter as history, news_ranker as rank
from src import telegram_sender as telegram
from src.grounding import verify_summary_grounding


@pytest.mark.parametrize("source,changed", [
    ("64 GB", "999 GiB"), ("10 ms", "900 µs"), ("32 GiB", "32 GB"),
    ("10 µs", "10 ns"), ("6 MiB/s", "6 MiB"), ("1.5 GHz", "15 GHz"),
    ("128K input and 8K output", "128K output"), ("12 ms", "−12 ms"),
    ("-10 ms", "10 ms"), ("+10%", "−10%"), ("12 ms", "- 12 ms"),
    ("2x", "−2x"), ("$1 per request", "-$1 per request"),
    ("64 GB", "64 Gb"), ("10 seconds", "90 s"),
    ("Run ./bench fast", "Run ./bench fast in prod"),
    ("Run python job.py", "Run python job.py a"),
    ("64 GB", "64 Gbps"), ("4 TFLOPS", "8 TFLOPS"),
    ("Run `pip install demo`", "Run `pip install demo extra`"),
    ("Run `python job.py 'a b'`", "Run `python job.py a b`"),
    ("Run `./bench --mode fast`", "Run `./bench --mode fast extra`"),
    ("Run `python job.py`", "Run `python job.py test`"),
    ("Run `python job.py`", "Run python job.py test"),
    ("Run `tool build app`", "Run `tool build app --extra`"),
])
def test_artifacts(source, changed):
    def accepted(text):
        return verify_summary_grounding({"what_shipped": text}, {"article_text": source})[0]
    assert accepted(source)
    assert not accepted(changed)


@pytest.mark.parametrize("status,body", [
    (400, {"ok": True, "result": {"message_id": 1}}),
    (200, {"ok": False, "error_code": 400, "result": {"message_id": 1}}),
    (400, {"ok": False, "error_code": 403}),
    (400, {"ok": False, "error_code": 400, "message_id": 1}),
    (200, {"ok": True, "result": None}),
])
def test_contradiction_stays_locked(status, body, claim_for):
    claim = claim_for("hello")
    with patch("src.telegram_sender.requests.post") as post:
        post.return_value.status_code = status
        post.return_value.json.return_value = body
        with pytest.raises(telegram.AmbiguousDeliveryError):
            telegram.send_telegram_message("fake", "fake", "hello", claim=claim)
        post.assert_called_once()


@pytest.mark.parametrize("reason", ["length", "content_filter", None])
def test_incomplete_verdict(reason):
    choice = Mock(finish_reason=reason)
    choice.message.content = '{"keep":[1],"reject":[]}'
    with patch.object(rank, "OpenAI"), patch.object(rank, "_call_openai_ranking") as call:
        call.return_value.choices = [choice]
        assert rank.rank_news_ranked([{"title": "test"}], "fake") == []
        assert rank.get_last_ranking_outcome()[0] == "operational_error"


@pytest.mark.parametrize("body", [
    '{"keep":[1],"reason":false}', '{"keep":[1],"extra":true}',
    '{"keep":[{"index":1,"line":null}]}', '{"keep":[],"reject":[1],"abstain":false}',
    '{"keep":[],"reject":[{"index":1,"score":false}]}',
    '{"keep":[{"index":1,"unknown":1}]}',
])
def test_schema(body):
    assert rank._parse_verdict(body, 1) is None


@pytest.mark.parametrize("status", ["delivered", "ambiguous_delivery"])
def test_preserve_history(status):
    data = {}
    with patch.object(history, "load_json", return_value=data), patch.object(history, "save_json"):
        history.export_digest("original", 1, status == "delivered", delivery_status=status)
        before = json.dumps(data)
        history.export_digest("", 0, False, delivery_status="skipped")
        assert json.dumps(data) == before


def test_midnight_no_history(env_vars):
    with patch.object(claims, "now_local") as clock:
        clock.return_value = datetime(2026, 12, 13, 23, 59, 59, tzinfo=ZoneInfo("America/Chicago"))
        ok, handle = claims.acquire_sending_claim()
        assert ok
        clock.return_value = datetime(2026, 12, 14, tzinfo=ZoneInfo("America/Chicago"))
        assert claims.mark_delivered_today("test", owner=handle)
        # No history file survived the first process. Redis alone must block B.
        assert not claims.acquire_sending_claim()[0]


@pytest.mark.parametrize("payload", ["length", "duplicate"])
def test_incomplete_or_duplicate_summary(payload, sample_paper):
    from src import news_summarizer as summary
    body = dict.fromkeys(summary.SUMMARY_FIELDS, "Example")
    body["release_type"] = "model"
    choice = Mock(finish_reason="stop" if payload == "duplicate" else "length")
    content = json.dumps(body)
    if payload == "duplicate":
        content = '{"release_type":"api",' + content[1:]
    choice.message.content = content
    with patch.object(summary, "OpenAI"), patch.object(summary, "call_json") as call:
        call.return_value.choices = [choice]
        result = summary.summarize_release(sample_paper, "fake")
        assert not result["grounding_passed"]
        assert result["grounding_status"].startswith("summary_generation_failed:")
        call.assert_called_once()


def test_preflight_reports_infrastructure_failure(env_vars, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["digest_claim", "check"])
    with patch.object(claims, "kv_get_raw", side_effect=OSError("private-url")):
        assert claims.main() == 1
        output = capsys.readouterr()
        assert not output.out and "private-url" not in output.err
    assert claims.acquire_sending_claim()[0]
    assert claims.main() == 0
    assert capsys.readouterr().out.strip() == "false"


def test_guards_propagate_shell_exit_codes():
    import subprocess
    from pathlib import Path

    import sys

    bash = "bash"
    if sys.platform == "win32":
        # Windows System32 bash.exe launches WSL, which may have no distribution.
        git_exec = subprocess.check_output(["git", "--exec-path"], text=True).strip()
        git_bash = Path(git_exec).parents[2] / "bin" / "bash.exe"
        if git_bash.is_file():
            bash = str(git_bash)

    workflow = Path(".github/workflows/daily-news.yml").read_text()
    for command in ("src.digest_claim check", "src.schedule_guard check daily"):
        line, = [line for line in workflow.splitlines() if f"python3 -m {command}" in line]
        result = subprocess.run([bash, "-c", "python3() { return 17; }\n" + line + "\nexit 0"])
        assert result.returncode == 17


def test_attempt_owner_and_payload_integrity(claim_for):
    handle = claim_for("hello")
    assert claims.default_owner() != handle.owner
    with patch.object(telegram.requests, "post") as post:
        with pytest.raises(claims.ClaimAcquisitionError):
            telegram.send_telegram_message("fake", "fake", "modified", claim=handle)
        with patch.object(claims, "kv_get_raw", return_value=None):
            with pytest.raises(claims.ClaimAcquisitionError):
                telegram.send_telegram_message("fake", "fake", "hello", claim=handle)
        post.assert_not_called()


def test_no_retry_after_midnight(env_vars):
    with patch.object(claims, "now_local") as clock, patch("time.sleep"), \
            patch.object(telegram.requests, "post") as post:
        clock.return_value = datetime(2026, 12, 13, 23, 59, 59)
        _, handle = claims.acquire_sending_claim(message="hello")

        def timeout(*args, **kwargs):
            clock.return_value = datetime(2026, 12, 14)
            raise telegram.requests.ConnectTimeout()

        post.side_effect = timeout
        with pytest.raises(claims.ClaimAcquisitionError):
            telegram.send_telegram_message("fake", "fake", "hello", claim=handle)
        post.assert_called_once()


@pytest.mark.parametrize("failure", ["redis", "archive", "midnight", "contradiction"])
def test_no_resend_after_uncertain_persistence(env_vars, monkeypatch, failure):
    import main

    item = {"title": "Release", "article_text": "Example", "url": "https://example.org"}
    clock = Mock(return_value=datetime(2026, 12, 13, 23, 59, 58))
    monkeypatch.setattr(main, "now_local", clock)
    monkeypatch.setattr(claims, "now_local", clock)
    monkeypatch.setattr(main, "has_delivered_or_ambiguous_on_date", lambda day: False)
    monkeypatch.setattr(main, "get_sent_top_paper_ids", set)
    monkeypatch.setattr(main, "fetch_all", lambda **kw: [item])
    monkeypatch.setattr(main, "attach_article_text", lambda items: items)
    monkeypatch.setattr(main, "rank_news_ranked", lambda items, key: items)
    monkeypatch.setattr(main, "summarize_release", lambda i, key: dict(i, grounding_passed=True))
    archive = Mock()
    monkeypatch.setattr(main, "export_digest", archive)
    if failure in {"redis", "midnight"}:
        monkeypatch.setattr(claims, "kv_compare_and_set", Mock(return_value=False))
    if failure in {"archive", "midnight"}:
        archive.side_effect = OSError("disk full")

    def respond(*args, **kwargs):
        if failure == "midnight":
            clock.return_value = datetime(2026, 12, 14)
        response = Mock(status_code=400 if failure == "contradiction" else 200)
        response.json.return_value = {"ok": True, "result": {"message_id": 5}}
        return response

    with patch.object(telegram.requests, "post", side_effect=respond) as post:
        with pytest.raises(SystemExit) as error:
            main.main()
        assert error.value.code == 1
        assert archive.call_args.kwargs["delivery_status"] == (
            "ambiguous_delivery" if failure == "contradiction" else "delivered"
        )
        main.main()
        post.assert_called_once()
        archive.assert_called_once()
