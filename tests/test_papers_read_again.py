"""The noon digest asks Hugging Face again after a failed read and says why it failed."""

import io
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from src.fetchers import huggingface_fetcher as papers
from src.fetchers._health import reset_source_health, snapshot_source_health

REFUSED = '✖ "date" must be less than or equal to "2026-12-31T00:00:00.000Z"\n  → at date'


def refusal(status=400, body=None):
    text = json.dumps({"error": REFUSED}) if body is None else body
    return urllib.error.HTTPError(
        papers.HF_DAILY_PAPERS_URL, status, "refused", {}, io.BytesIO(text.encode())
    )


def listing(title="Paper"):
    listed = datetime.now(timezone.utc).isoformat()
    return [{"paper": {"id": "2612.00001", "title": title, "upvotes": 50,
                       "submittedOnDailyAt": listed}}]


@pytest.fixture
def site(monkeypatch):
    """Give the answers in order, repeating the last one, without real waiting."""

    def start(*answers):
        left, asked, pauses = list(answers), [], []

        def urlopen(request, timeout):
            asked.append(request.full_url.rsplit("=", 1)[1])
            answer = left.pop(0) if len(left) > 1 else left[0]
            if callable(answer):
                answer = answer()
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(json.dumps(answer).encode())

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(time, "sleep", pauses.append)
        reset_source_health()
        return asked, pauses

    return start


def test_a_refused_list_is_read_again(site):
    asked, pauses = site(refusal(), listing())
    assert [item["title"] for item in papers.fetch_huggingface_papers()] == ["Paper"]
    assert len(set(asked)) == 1 and len(pauses) == 1
    health = snapshot_source_health()["HF Papers"]
    assert (health["succeeded"], health["failed"], health["error"]) == (1, 0, "")


@pytest.mark.parametrize(
    "answer", [TimeoutError("timed out"), urllib.error.URLError("reset"), refusal(429)]
)
def test_other_passing_failures_are_read_again(site, answer):
    asked, _ = site(answer, listing())
    assert len(papers.fetch_huggingface_papers()) == 1
    assert len(asked) == 2 and len(set(asked)) == 1


def test_a_lasting_failure_stops_and_names_the_reason(site, caplog):
    asked, pauses = site(refusal)
    assert papers.fetch_huggingface_papers() == []
    today = datetime.now(timezone.utc).date()
    assert asked == [str(today)] * 4 + [str(today - timedelta(days=1))] * 4
    assert sum(pauses) < 60
    health = snapshot_source_health()["HF Papers"]
    assert (health["attempted"], health["failed"]) == (2, 2)
    assert "HTTP 400" in health["error"] and "2026-12-31" in health["error"]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 2
    assert all("HTTP 400" in text and "\n" not in text for text in errors)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (lambda: refusal(503, "<html>"), "HTTP 503"),
        (lambda: refusal(502, "[]"), "HTTP 502"),
        (lambda: refusal(500, json.dumps({"error": "x" * 5_000})), "HTTP 500"),
        (TimeoutError("timed out"), "TimeoutError: timed out"),
        ({"error": "not a list"}, "TypeError: answer is not a list"),
    ],
)
def test_every_kind_of_failure_has_a_short_reason(site, answer, reason):
    site(answer)
    assert papers.fetch_huggingface_papers() == []
    error = snapshot_source_health()["HF Papers"]["error"]
    assert reason in error and len(error) <= 200


def test_yesterday_is_used_but_todays_failure_is_kept(site):
    site(*[refusal] * 4, listing("Yesterday"))
    assert [item["title"] for item in papers.fetch_huggingface_papers()] == ["Yesterday"]
    health = snapshot_source_health()["HF Papers"]
    assert (health["succeeded"], health["failed"]) == (1, 1)
    assert "HTTP 400" in health["error"]


def test_the_outage_line_names_the_reason(site, caplog, monkeypatch):
    from src import fetcher

    site(refusal)
    # Restored afterwards, since later tests read the last run's health.
    monkeypatch.setattr(fetcher, "_LAST_FETCH_HEALTH", {})
    for name in ("fetch_blog_posts", "fetch_github_releases", "fetch_hackernews_stories",
                 "fetch_openai_changelog", "fetch_anthropic_posts",
                 "fetch_anthropic_release_notes"):
        monkeypatch.setattr(fetcher, name, lambda **_: [])
    assert fetcher.fetch_all() == []
    lines = [r.getMessage() for r in caplog.records if "Collector HF Papers" in r.getMessage()]
    assert len(lines) == 1 and "HTTP 400" in lines[0]
