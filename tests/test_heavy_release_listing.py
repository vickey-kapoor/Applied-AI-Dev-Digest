"""A listing too heavy to download is read again without its attached files."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from src.fetchers import expanded_registry as registry

START = datetime(2026, 12, 27, tzinfo=timezone.utc)
REPO = "ggml-org/llama.cpp"
PER_DAY = 10


class Response:
    is_redirect = False

    def __init__(self, body, links=None, status=200):
        self.body, self.links, self.status_code = body, links or {}, status

    def iter_content(self, chunk_size):
        for at in range(0, len(self.body), chunk_size):
            yield self.body[at : at + chunk_size]

    def close(self):
        pass


class GitHub:
    """A public listing of 8 MB pages, and a GraphQL listing of the same releases."""

    def __init__(self, count=12_000):
        newest = START + timedelta(days=3)
        self.nodes = [
            {
                "tagName": f"b{count - n}",
                "createdAt": (newest - timedelta(days=n / PER_DAY)).isoformat(),
                "publishedAt": (newest - timedelta(days=n / PER_DAY)).isoformat(),
                "isDraft": False,
                "isPrerelease": False,
                "description": "A substantive release note. " * 10,
            }
            for n in range(count)
        ]
        self.full_pages = self.slim_pages = 0
        self.answer = lambda answer: answer

    def get(self, url, **_):
        self.full_pages += 1
        page = self.full_pages
        assert url == registry._release_page_url(REPO, page)
        # Creation dates here are commit dates, which do not follow the order.
        rows = [
            {
                "draft": False,
                "prerelease": False,
                "created_at": (START - timedelta(days=n % 7)).isoformat(),
                "published_at": START.isoformat(),
                "tag_name": f"b{n}",
                "assets": "x" * 80_000,
            }
            for n in range(100)
        ]
        following = registry._release_page_url(REPO, page + 1)
        return Response(json.dumps(rows).encode(), {"next": {"url": following}})

    def post(self, url, json=None, headers=None, allow_redirects=True, **_):
        assert url == "https://api.github.com/graphql"
        assert headers["Authorization"] == "Bearer test-token"
        assert allow_redirects is False
        assert "field: CREATED_AT, direction: DESC" in json["query"]
        asked = json["variables"]
        assert (asked["owner"], asked["name"]) == ("ggml-org", "llama.cpp")
        first = int(asked["after"] or 0)
        assert first == self.slim_pages * 100
        self.slim_pages += 1
        end = first + asked["size"]
        listing = {
            "nodes": self.nodes[first:end],
            "pageInfo": {
                "hasNextPage": end < len(self.nodes),
                "endCursor": str(end),
            },
        }
        answer = self.answer({"data": {"repository": {"releases": listing}}})
        return Response(registry.json.dumps(answer).encode())


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")

    def start(**options):
        made = GitHub(**options)
        monkeypatch.setattr(requests, "get", made.get)
        monkeypatch.setattr(requests, "post", made.post)
        return made

    return start


def collect():
    adapter = registry.expanded_adapters()[f"GitHub:{REPO}"]
    try:
        page = adapter(START, None)
    except ValueError as error:
        return str(error)
    return [item.url.rsplit("/", 1)[1] for item in page.items]


def test_a_heavy_listing_is_confirmed_without_its_files(github):
    made = github()
    made.nodes[5]["tagName"] = "v2.0.0"
    # Drafted weeks before the window, published inside it.
    made.nodes[450].update(
        tagName="v3.0.0", publishedAt=(START + timedelta(hours=1)).isoformat()
    )
    assert collect() == ["v2.0.0", "v3.0.0"]
    assert made.full_pages == 3  # 24 MB, then the short listing takes over.
    # 93 days of ten releases a day end on page 10.
    assert made.slim_pages == 10


def test_a_short_history_is_read_to_its_end(github):
    made = github(count=250)
    made.nodes[-1].update(tagName="v4.0.0", publishedAt=START.isoformat())
    assert collect() == ["v4.0.0"]
    assert made.slim_pages == 3


def test_a_listing_out_of_order_is_never_confirmed(github):
    made = github()
    made.nodes[150], made.nodes[350] = made.nodes[350], made.nodes[150]
    assert collect() == "GitHub slim release listing out of order"


def _stuck(answer):
    answer["data"]["repository"]["releases"]["pageInfo"]["endCursor"] = None
    return answer


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda answer: {**answer, "errors": [{"type": "X"}]}, "query failed"),
        (lambda answer: {"data": {"repository": None}}, "Invalid GitHub slim"),
        (lambda answer: [], "query failed"),
        (_stuck, "slim release pagination"),
    ],
)
def test_an_incomplete_answer_is_never_confirmed(github, damage, message):
    github().answer = damage
    assert message in collect()


@pytest.mark.parametrize("field", ["createdAt", "publishedAt", "isDraft"])
def test_a_release_missing_a_needed_field_is_never_confirmed(github, field):
    github().nodes[3][field] = None
    assert isinstance(collect(), str)


def test_the_short_listing_is_bounded(github, monkeypatch):
    github()
    monkeypatch.setattr(registry, "_MAX_SLIM_PAGE_BYTES", 1000)
    assert "slim release page exceeds byte limit" in collect()


def test_a_refused_short_listing_is_never_confirmed(github, monkeypatch):
    github()
    monkeypatch.setattr(requests, "post", lambda *_a, **_k: Response(b"{}", status=403))
    assert collect() == "GitHub slim release listing unavailable"
