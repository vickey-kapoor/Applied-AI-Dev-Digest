"""A repository with thousands of releases never blocks a collection."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from src.fetchers import expanded_registry as registry

START = datetime(2026, 12, 27, tzinfo=timezone.utc)
REPO = "ggml-org/llama.cpp"
PER_DAY = 10


def release(number, created, published=None, tag=None):
    return {
        "draft": False,
        "prerelease": False,
        "created_at": created.isoformat(),
        "published_at": (published or created).isoformat(),
        "tag_name": tag or f"b{number}",
        "body": "A substantive release note. " * 10,
    }


class Listing:
    """GitHub's listing, newest creation first, with a next link until the end."""

    def __init__(self, count):
        newest = START + timedelta(days=3)
        self.rows = [
            release(count - n, newest - timedelta(days=n / PER_DAY))
            for n in range(count)
        ]
        self.read = 0

    def get(self, url, **_):
        self.read += 1
        page, listing = self.read, self
        assert url == registry._release_page_url(REPO, page)

        class Response:
            status_code = 200
            is_redirect = False
            links = (
                {"next": {"url": registry._release_page_url(REPO, page + 1)}}
                if page * 100 < len(listing.rows)
                else {}
            )

            def iter_content(self, chunk_size):
                rows = listing.rows[(page - 1) * 100 : page * 100]
                yield json.dumps(rows).encode()

            def close(self):
                pass

        return Response()


@pytest.fixture
def listing(monkeypatch):
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")

    def start(count):
        made = Listing(count)
        monkeypatch.setattr(requests, "get", made.get)
        return made

    return start


def collect():
    adapter = registry.expanded_adapters()[f"GitHub:{REPO}"]
    return [item.url.rsplit("/", 1)[1] for item in adapter(START, None).items]


def test_a_long_history_is_confirmed_without_reading_all_of_it(listing):
    history = listing(12_000)
    history.rows[5]["tag_name"] = "v2.0.0"
    # Created weeks before the window, published inside it.
    history.rows[450].update(
        tag_name="v3.0.0", published_at=(START + timedelta(hours=1)).isoformat()
    )
    try:
        found = collect()
    except ValueError as error:
        found = str(error)
    assert found == ["v2.0.0", "v3.0.0"]
    # 93 days of ten releases a day end on page 10, so page 11 is all older.
    assert history.read == 11


@pytest.mark.parametrize("damage", [350, 1150, "date"])
def test_a_long_history_without_proven_order_is_never_confirmed(listing, damage):
    history = listing(12_000)
    if damage != "date":
        # 1150 would lie past the end of a scan that stopped early.
        first, second = history.rows[150], history.rows[damage]
        first["created_at"], second["created_at"] = (
            second["created_at"],
            first["created_at"],
        )
    else:
        del history.rows[150]["created_at"]
    with pytest.raises(ValueError, match="page limit"):
        collect()
    assert history.read == 100


def test_an_ordinary_history_is_still_read_to_its_end(listing):
    history = listing(950)
    history.rows = [
        {**row, "created_at": "2025-01-01T00:00:00+00:00"} for row in history.rows
    ]
    history.rows[-1].update(tag_name="v4.0.0", published_at=START.isoformat())
    assert collect() == ["v4.0.0"]
    assert history.read == 10
