"""Hugging Face's servers can name different latest days, some of them days old."""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from src.fetchers import expanded_registry as registry

SLOT = datetime(2027, 1, 2, 2, tzinfo=timezone.utc)
START = SLOT - timedelta(hours=72)  # The first day's paper is an hour too old.


class Response:
    def __init__(self, url, status, body):
        self.url, self.status_code, self.body = url, status, body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, chunk_size):
        yield self.body[:chunk_size]


def refusal(latest):
    error = f'✖ "date" must be less than or equal to "{latest}T00:00:00.000Z"\n  → at date'
    return 400, json.dumps({"error": error})


@pytest.fixture
def site(monkeypatch):
    """Serve one paper a day. Listed days first give the named answers in order."""

    def start(answers):
        asked = []

        def get(url, accept):
            day = url.rsplit("=", 1)[1]
            asked.append(day)
            if answers.get(day):
                return Response(url, *answers[day].pop(0))
            paper = {"paper": {"id": f"2612.0{day.replace('-', '')[-4:]}"},
                     "publishedAt": f"{day}T01:00:00.000Z"}
            return Response(url, 200, json.dumps([paper]))

        monkeypatch.setattr(registry, "_get", get)
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        return asked

    return start


def collect():
    try:
        page = registry.expanded_adapters()["HF Papers"](START, None)
    except ValueError:
        return "failed"
    return [item.url.rsplit("/", 1)[1][-4:] for item in page.items]


@pytest.mark.parametrize("day", ["2027-01-01", "2027-01-02"])
def test_a_day_refused_by_a_server_that_is_behind_is_asked_again(site, day):
    asked = site({day: [refusal("2026-12-31")] * 2})
    found = collect()
    assert found == ["1231", "0101", "0102"]
    assert asked.count(day) == 3


def test_the_newest_day_is_empty_once_a_current_server_says_so(site):
    site({"2027-01-02": [refusal("2026-12-31"), refusal("2027-01-01")]})
    assert collect() == ["1231", "0101"]


@pytest.mark.parametrize("day", ["2027-01-01", "2027-01-02"])
def test_a_day_that_stays_refused_fails_the_source(site, day):
    asked = site({day: [refusal("2026-12-31")] * 50})
    assert collect() == "failed"
    assert asked.count(day) == 5


def test_an_older_day_is_never_empty(site):
    # Here the refusal names the day before, which is only accepted for the newest day.
    site({"2027-01-01": [refusal("2026-12-31")] * 50})
    assert collect() == "failed"


def test_a_refusal_that_is_not_about_the_date_is_not_repeated(site):
    asked = site({"2027-01-02": [(400, '{"error": "Bad request"}')]})
    assert collect() == "failed"
    assert asked.count("2027-01-02") == 1
