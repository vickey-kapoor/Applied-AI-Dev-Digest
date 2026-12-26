"""Paper listings must request the API maximum and never confirm a full page."""

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from src.fetchers import expanded_registry as registry

START = datetime(2026, 12, 21, 11, tzinfo=UTC)
BUSY_DAY = "2026-12-23"


def serve(monkeypatch, listed):
    """Mimic the API: 50 rows by default, at most 100 when requested.

    ``listed`` maps each day to its paper count. IDs never repeat across days.
    """
    first_id = {day: 1000 * index for index, day in enumerate(sorted(listed))}

    def read(url, accept):
        query = parse_qs(urlsplit(url).query)
        limit = int(query.get("limit", ["50"])[0])
        assert limit <= 100, "The API rejects larger limits"
        [day] = query["date"]
        total = listed.get(day, 0)
        return json.dumps(
            [
                {
                    "paper": {"id": f"2612.{first_id[day] + number:05d}"},
                    "publishedAt": "2026-12-22T12:00:00.000Z",
                }
                for number in range(min(total, limit))
            ]
        )

    monkeypatch.setattr(registry, "_read", read)


def test_papers_beyond_default_page_are_collected(monkeypatch):
    serve(monkeypatch, {BUSY_DAY: 56})
    page = registry._papers(START, None)
    assert len(page.items) == 56
    assert page.items[-1].url == "https://arxiv.org/abs/2612.00055"


def test_short_paper_listing_is_complete(monkeypatch):
    serve(monkeypatch, {BUSY_DAY: 42})
    assert len(registry._papers(START, None).items) == 42


@pytest.mark.parametrize("listed", [100, 130])
def test_full_paper_page_is_incomplete(monkeypatch, listed):
    serve(monkeypatch, {BUSY_DAY: listed})
    with pytest.raises(ValueError, match="Paper listing reaches replay limit"):
        registry._papers(START, None)


def test_papers_across_days_within_window_limit_are_collected(monkeypatch):
    serve(monkeypatch, {"2026-12-22": 50, BUSY_DAY: 50})
    page = registry._papers(START, None)
    assert len({item.url for item in page.items}) == 100


def test_papers_across_days_beyond_window_limit_are_incomplete(monkeypatch):
    serve(monkeypatch, {"2026-12-22": 50, BUSY_DAY: 51})
    with pytest.raises(ValueError, match="Source exceeds replay limit"):
        registry._papers(START, None)
