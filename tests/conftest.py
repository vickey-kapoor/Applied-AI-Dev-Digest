"""Shared pytest fixtures for AI Dev Digest tests."""

from datetime import datetime, timedelta, timezone

import pytest
from unittest.mock import Mock, patch


@pytest.fixture(autouse=True)
def isolated_same_day_digest_check():
    """Isolate the checkout's live digest history."""
    with patch("main.has_delivered_or_ambiguous_on_date", return_value=False):
        yield


@pytest.fixture(autouse=True)
def isolated_held_launches():
    """Keep launches held in the checkout's live history out of unrelated tests.

    The daily run tests its own data commit, so a real held launch would
    otherwise join every test's candidates. See tests/test_held_launches.py.
    """
    with patch("main.read_held", return_value=[], create=True):
        yield


@pytest.fixture(autouse=True)
def no_outbound_article_fetches():
    """Keep the suite hermetic now that ranking opens every candidate's link.

    main.py fetches article text for the whole candidate pool before ranking,
    so any test that drives the pipeline would otherwise make one real HTTP
    request per fixture URL. They would still pass — fetch_article_text
    swallows every failure — but the suite would be slow and dependent on the
    network, and a test asserting on what the ranker saw would depend on what
    a live page happened to say.

    Tests that exercise fetching patch `_get` themselves; that patch is
    applied inside this one and wins for its duration.
    """
    with patch(
        "src.article_fetcher._get",
        side_effect=AssertionError("tests must not make real HTTP requests"),
    ):
        yield


@pytest.fixture(autouse=True)
def no_outbound_model_calls():
    """Keep the suite off api.openai.com.

    Only the article fetcher was guarded, and the gap was not theoretical: when
    the single-candidate shortcut was removed from rank_news_ranked,
    test_single_paper_returned started constructing a real client with
    "test_api_key", making a request, retrying it twice, and passing anyway —
    the ranker swallows a failed call and returns date order, which was what
    that test asserted. It went from instant to 4.4 seconds and nobody failed.

    The client is replaced rather than banned, because a test may legitimately
    reach the line that builds one while patching the call below it. What
    raises is the request itself. A test that patches OpenAI or
    _call_openai_ranking itself does so inside this fixture and wins for its
    duration.
    """
    def _refuse(*args, **kwargs):
        # pytest.fail, not raise: pytest's Failed is a BaseException, so it
        # passes through both retry_with_backoff(exceptions=(Exception,)) and
        # the `except Exception` in rank_news_ranked and summarize_release. An
        # AssertionError here was retried with real backoff sleeps and then
        # swallowed, and the ranker returned the input list — so a test
        # asserting date order could still pass without a verdict, which is
        # the failure this fixture exists to make impossible.
        pytest.fail(
            "tests must not call the model — patch OpenAI or the module's "
            "_call_openai* helper"
        )

    def _client(*args, **kwargs):
        client = Mock()
        client.chat.completions.create.side_effect = _refuse
        client.responses.create.side_effect = _refuse
        return client

    with patch("src.news_ranker.OpenAI", side_effect=_client), patch(
        "src.news_summarizer.OpenAI", side_effect=_client
    ):
        yield


@pytest.fixture
def sample_paper():
    """Sample item dictionary."""
    return {
        "title": "GPT-4o mini now available in the API",
        "summary": "OpenAI launches GPT-4o mini with 128K context, function calling, and JSON mode at $0.15/1M input tokens.",
        "url": "https://openai.com/blog/gpt-4o-mini",
        "source": "OpenAI",
        "published": "2024-07-18T00:00:00",
        "type": "announcement",
    }


@pytest.fixture
def sample_papers(sample_paper):
    """List of sample items."""
    return [
        sample_paper,
        {
            "title": "Claude 3.5 Sonnet launches with tool use support",
            "summary": "Anthropic releases Claude 3.5 Sonnet with improved tool use and 200K context window.",
            "url": "https://www.anthropic.com/news/claude-3-5-sonnet",
            "source": "Anthropic",
            "published": "2024-06-20T00:00:00",
            "type": "announcement",
        },
        {
            "title": "Gemini 1.5 Pro available with 1M token context",
            "summary": "Google DeepMind launches Gemini 1.5 Pro with a 1 million token context window via API.",
            "url": "https://deepmind.google/technologies/gemini/pro/",
            "source": "Google DeepMind",
            "published": "2024-05-14T00:00:00",
            "type": "announcement",
        },
    ]


@pytest.fixture
def sample_paper_with_summary(sample_paper):
    """Sample item with a generated structured lab-release brief."""
    paper = sample_paper.copy()
    paper["what_shipped"] = "OpenAI released GPT-4o mini, a smaller GPT-4-class model, in the API."
    paper["capabilities"] = "128K context with function calling and JSON mode. Benchmarks are reported close to GPT-4o on coding and reasoning."
    paper["availability"] = "Generally available in the API today at $0.15 per 1M input tokens."
    paper["why_it_matters"] = "Drops the price floor for GPT-4-class quality, making high-volume classification and extraction workloads viable."
    paper["caveats"] = "Benchmark numbers are self-reported and the announcement gives no independent evaluation."
    paper["release_type"] = "model"
    paper["summary"] = "OpenAI released GPT-4o mini, a smaller GPT-4-class model, in the API. 128K context with function calling and JSON mode."
    return paper


@pytest.fixture
def sample_paper_with_detailed_summary(sample_paper_with_summary):
    """Sample item carrying the long-form brief."""
    paper = sample_paper_with_summary.copy()
    paper["detailed_summary"] = """**What shipped**
OpenAI released GPT-4o mini, a smaller GPT-4-class model, in the API.

**Capabilities**
128K context with function calling and JSON mode. Benchmarks are reported close to GPT-4o on coding and reasoning.

**Availability**
Generally available in the API today at $0.15 per 1M input tokens.

**Why it matters**
Drops the price floor for GPT-4-class quality, making high-volume classification and extraction workloads viable.

**Caveats**
Benchmark numbers are self-reported and the announcement gives no independent evaluation."""
    return paper


@pytest.fixture
def mock_openai_response():
    """Mock OpenAI API response matching RANKING_SCHEMA."""
    mock_response = Mock()
    mock_response.choices = [Mock(finish_reason="stop")]
    mock_response.choices[0].message.content = (
        '{"keep": [{"index": 1, "line": "New model release"}], '
        '"reject": [2, 3], "reason": "New model release"}'
    )
    return mock_response


@pytest.fixture
def mock_openai_summary_response():
    """Mock OpenAI API response for summarization."""
    mock_response = Mock()
    mock_response.choices = [Mock(finish_reason="stop")]
    mock_response.choices[0].message.content = '{"what_shipped": "Test what shipped.", "capabilities": "Test capabilities.", "availability": "Test availability.", "why_it_matters": "Test why it matters.", "caveats": "Test caveats.", "release_type": "model"}'
    return mock_response


@pytest.fixture
def mock_blog_feed():
    """Mock blog RSS feed response.

    Dated relative to now: the blog fetcher selects entries by recency window,
    so a hardcoded date silently ages out of every window and the fixture
    quietly starts returning nothing.
    """
    recent = datetime.now(timezone.utc) - timedelta(hours=2)
    return {
        "bozo": False,
        "entries": [
            {
                "title": "Introducing GPT-4o mini API",
                "summary": "OpenAI launches a new affordable model for developers.",
                "link": "https://openai.com/blog/gpt-4o-mini",
                "published": recent.isoformat(),
                "published_parsed": recent.timetuple()[:9],
            }
        ],
    }


@pytest.fixture
def env_vars(monkeypatch):
    """Set up required environment variables for testing."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("OPENAI_API_KEY", "test_openai_key")
    # Exercise the production claim path with an isolated, in-memory KV transport.
    monkeypatch.setenv("KV_REST_API_URL", "https://kv.invalid")
    monkeypatch.setenv("KV_REST_API_TOKEN", "fake")
    store = {}

    def fake_request(method, path, command):
        op, key, *args = command
        if op == "GET":
            return {"result": store.get(key)}
        if op == "SET":
            if key in store:
                return {"result": None}
            store[key] = args[0]
            return {"result": "OK"}
        assert op == "EVAL"
        _, key_name, expected, *replacement = args
        if store.get(key_name) != expected:
            return {"result": None}
        if replacement:
            store[key_name] = replacement[0]
            return {"result": "OK"}
        del store[key_name]
        return {"result": 1}

    monkeypatch.setattr("src.kv_client._kv_request", fake_request)


@pytest.fixture
def claim_for(env_vars):
    """Create a real payload-bound handle against the isolated test store."""
    from src.digest_claim import acquire_sending_claim

    def acquire(message):
        won, claim = acquire_sending_claim(message=message)
        assert won
        return claim
    return acquire
