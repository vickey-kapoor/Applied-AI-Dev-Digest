"""Independent Phase A cases. The three v1 evaluation files stay frozen."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from unittest.mock import Mock, patch

import pytest

from src import digest_claim, fetcher, kv_client, telegram_sender
from src.fetchers._health import record_source_health
from src.grounding import verify_summary_grounding
from src.news_ranker import _parse_verdict


@pytest.mark.parametrize("source,claim", [
    ("1M tokens", "a billion tokens"),
    ("2M tokens", "1M to 2M tokens"),
    ("1M tokens", "1M billion tokens"),
    ("1M input tokens / 2M output tokens", "1M output tokens"),
    ("1M tokens", "2M-token window"),
    ("The price is $1.25 per request", "Version v1.25"),
    ("https://lab.example/1.25/release", "Version v1.25"),
    ("1M tokens", "two million tokens"),
    ("1M tokens", "one hundred million tokens"),
    ("1M tokens", "1M tokens per minute"),
    ("1M tokens", "1M tokens per request"),
    ("1M tokens", "1M cached tokens"),
    ("1M tokens", "1M training tokens"),
    ("1M tokens", "1M output tokens"),
    ("1M tokens", "1M tokens/s"),
    ("1M tokens", "1M-token context"),
    ("1M tokens", "1M-token output"),
    ("Latency -10%", "Latency +10%"),
    ("Latency 10%", "Latency increased by 10%"),
    ("128 million tokens of context", "1M tokens of context"),
    ("2 billion parameters", "1B parameters"),
    ("1M parameters", "1M tokens"),
    ("1M input tokens", "1M output tokens"),
    ("Training used 1M tokens. Context is 128K tokens.", "Context is 1M tokens"),
    ("1M requests", "1M tokens"),
    ("$1 million", "$1"),
    ("$1 per million tokens", "$1 per thousand tokens"),
    ("11,000,000 tokens", "1M tokens"),
    ("1.2 million tokens", "2 million tokens"),
    ("1M tokens", "1,00,000 tokens"),
    ("1M tokens", "1e6 tokens"),
    ("1M tokens", "-1M tokens"),
    ("1M tokens", "1-2M tokens"),
    ("1.00000000000000000000000000001M tokens", "1M tokens"),
    ("MMLU 72.5 and GPQA 92.5", "MMLU 92.5"),
    ("Latency decreases by 10%, throughput increases by 10%.", "Latency increases by 10%."),
    ("python serve.py PROD.yaml", "python serve.py prod.yaml"),
    ("python serve.py prod.yaml", "python serve.py"),
])
def test_unsupported(source, claim):
    assert not verify_summary_grounding({"text": claim}, {"raw_summary": source})[0]


@pytest.mark.parametrize("source,claim", [
    ("a million tokens", "1M tokens"),
    ("two million tokens", "2M tokens"),
    ("1M-token context", "1 million tokens of context"),
    ("1 million tokens per minute", "1M tokens/min"),
    ("128 million tokens", "128M tokens"),
    ("128,000,000 tokens", "128M tokens"),
    ("one million tokens", "1M tokens"),
    ("1.5 billion parameters", "1500M params"),
    ("1,024 tokens", "1.024K tokens"),
    ("0.125M tokens", "125 thousand tokens"),
    ("1000000000 parameters", "1B parameters"),
    ("$1.50 million", "$1,500,000"),
    ("128K tokens", "128,000 tokens"),
    ("1M tokens/sec", "1 million tokens per second"),
])
def test_equivalent(source, claim):
    assert verify_summary_grounding({"text": claim}, {"article_text": source}) == (True, [])


@pytest.mark.parametrize("result", [False, 0, 1, "error", {}, []])
def test_bad_redis_ack_cannot_authorize_delivery(result):
    with patch("src.digest_claim.kv_configured", return_value=True), \
            patch("src.kv_client._kv_request", return_value={"result": result}):
        with pytest.raises(digest_claim.ClaimAcquisitionError):
            digest_claim.acquire_sending_claim()


def test_no_local_bypass(monkeypatch):
    monkeypatch.setenv("ALLOW_UNCLAIMED_LOCAL_SEND", "true")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with patch("src.digest_claim.kv_configured", return_value=False):
        with pytest.raises(digest_claim.ClaimAcquisitionError):
            digest_claim.acquire_sending_claim()


def test_concurrent_claim_survives_interruption():
    store = {}
    lock = Lock()

    def request(method, path, command):
        op, key, *args = command
        with lock:
            if op == "GET":
                return {"result": store.get(key)}
            assert op == "SET" and "NX" in args
            if key in store:
                return {"result": None}
            store[key] = args[0]
            return {"result": "OK"}

    with patch("src.digest_claim.kv_configured", return_value=True), \
            patch.object(kv_client, "_kv_request", side_effect=request), \
            ThreadPoolExecutor(8) as pool:
        attempts = list(pool.map(digest_claim.acquire_sending_claim, map(str, range(20))))
        owners = [owner for won, owner in attempts if won]
        assert len(owners) == 1
        assert not digest_claim.release_today(owners[0])
        assert not digest_claim.acquire_sending_claim("retry")[0]


@pytest.mark.parametrize("code", ["502", None, True, 200])
def test_uncertain_telegram_error_stays_locked(code, claim_for):
    claim = claim_for("test")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": False, "error_code": code}
    with patch("src.telegram_sender.requests.post", return_value=response) as post:
        with pytest.raises(telegram_sender.AmbiguousDeliveryError):
            telegram_sender.send_telegram_message("fake", "fake", "test", claim=claim)
        assert post.call_count == 1


@pytest.mark.parametrize("body", [
    '{"keep": [1, 1]}',
    '{"keep": [1], "keep": [1]}',
    '{"keep": [1]',
    '{"keep": [], "keep": [1]}',
    '{"keep": [1], "abstain": null}',
    '{"keep": [1], "reject": null}',
    '[{"keep": [1]}]',
])
def test_invalid_ranking(body):
    assert _parse_verdict(body, 1) is None


def test_partial_subrequests_do_not_produce_healthy_empty(monkeypatch):
    monkeypatch.setattr(fetcher, "_LAST_FETCH_HEALTH", {})

    def partial(**kwargs):
        record_source_health("Hacker News", attempted=2, succeeded=1, failed=1)
        return []

    for name in ("fetch_blog_posts", "fetch_github_releases", "fetch_huggingface_papers",
                 "fetch_openai_changelog", "fetch_anthropic_posts", "fetch_anthropic_release_notes"):
        monkeypatch.setattr(fetcher, name, Mock(return_value=[]))
    monkeypatch.setattr(fetcher, "fetch_hackernews_stories", partial)
    assert fetcher.fetch_all() == []
    assert fetcher.get_last_fetch_health()["partial_outage"]


@pytest.mark.parametrize("method", ["direct", "reader_proxy"])
def test_extraction_preserves_method(method):
    from src.article_fetcher import attach_article_text

    with patch("src.article_fetcher.fetch_article_with_provenance", return_value=("body", method)):
        item, = attach_article_text([{"url": "https://lab.example/article"}])
    assert item["article_fetch_method"] == method
    assert item["used_reader_proxy"] == (method == "reader_proxy")


@pytest.mark.parametrize("payload", [
    {}, {"what_shipped": "Release"}, {"release_type": "wrong"}, {"availability": 42}, {"extra": "field"}, [],
])
def test_malformed_summary_preserves_retry(env_vars, payload):
    import main

    from src.news_summarizer import SUMMARY_FIELDS

    if payload and "what_shipped" not in payload:
        payload = {**dict.fromkeys(SUMMARY_FIELDS, "example"), "release_type": "api", **payload}
    item = {"title": "Inference", "url": "https://lab.example/article",
            "article_text": "The service now offers a documented API for inference requests."}
    with patch("main.fetch_all", return_value=[item]), \
            patch("main.get_sent_top_paper_ids", return_value=set()), \
            patch("main.get_last_fetch_health", return_value={}), \
            patch("main.rank_news_ranked", return_value=[item]), \
            patch("src.news_summarizer._call_openai", return_value=json.dumps(payload)) as model, \
            patch("main.export_digest") as export, patch("main.send_telegram_message") as send:
        with pytest.raises(SystemExit) as error:
            main.main()
        model.assert_called_once()
        assert error.value.code == 1
        assert export.call_args.kwargs["failure_reason"] == "invalid_summary_payload"
        assert export.call_args.kwargs["delivery_status"] == "failed"
        send.assert_not_called()


def test_no_telegram_redirect_replay(claim_for):
    claim = claim_for("test")
    response = Mock(status_code=307)
    response.json.return_value = {"ok": True}
    with patch("src.telegram_sender.requests.post", return_value=response) as post:
        with pytest.raises(telegram_sender.AmbiguousDeliveryError):
            telegram_sender.send_telegram_message("fake", "fake", "test", claim=claim)
        assert post.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("source,valid,swapped", [
    ("The model supports 128K input tokens with 8K output tokens.",
     "8K output tokens", "128K output tokens"),
    ("128K input tokens plus 8K output tokens", "128K input tokens", "8K input tokens"),
    ("128K input tokens (8K output tokens)", "8K output tokens", "128K output tokens"),
    ("$1 per million input tokens with $5 per million output tokens",
     "$1 per 1M input tokens", "$1 per 1M output tokens"),
    ("Input costs $1 per million tokens with output priced at $3 per million tokens",
     "Output costs $3 per million tokens", "Input costs $3 per million tokens"),
    ("$1 for input vs $5 for output", "$1 for input", "$5 for input"),
])
def test_quantity_local_context(source, valid, swapped):
    assert verify_summary_grounding({"text": valid}, {"article_text": source}) == (True, [])
    assert not verify_summary_grounding({"text": swapped}, {"article_text": source})[0]


@pytest.mark.parametrize("prefix", ["python serve.py", "pip install"])
@pytest.mark.parametrize("source,changed", [
    ('"production config.yaml"', 'production config.yaml'),
    ('production config.yaml', '"production config.yaml"'),
    ('"production  config.yaml"', '"production config.yaml"'),
    ('" production "', '"production"'),
    ('"" config.yaml', 'config.yaml'),
    ('--config="production config.yaml"', '--config=production config.yaml'),
])
def test_command_argv_boundaries(prefix, source, changed):
    item = {"article_text": f"Run {prefix} {source}."}
    assert not verify_summary_grounding({"text": f"Run {prefix} {changed}."}, item)[0]
    equivalent = source.replace('"', "'")
    assert verify_summary_grounding({"text": f"Run {prefix} {equivalent}."}, item)[0]
