"""The three approved morning sources, replayed offline through the collector."""

import importlib
import importlib.util
import json
from datetime import UTC, datetime, timedelta

import pytest
import requests

from src import collection_runner, kv_client
from src.collect_digest import collect_digest
from src.collection_store import read_revision
from src.daily_snapshot import freeze_from_collection_runs
from src.fetchers import expanded_registry as registry
from src.prepare_snapshot import _resolve_events, decode_evidence, prepare_evidence
from src.shadow_rehearsal import _MemoryRedis

# The base revision lacks the adapter. Let it collect these tests and fail them.
_ADAPTER = "src.fetchers.hackernews_adapter"
hn = importlib.import_module(_ADAPTER) if importlib.util.find_spec(_ADAPTER) else None

NOW = datetime(2026, 12, 23, 11, tzinfo=UTC)
START = NOW - timedelta(hours=72)
NS = "offline"
TEXT = "This paragraph describes a tested agent harness in useful detail. " * 10
POST = "https://www.anthropic.com/news/launch"


def html(published="2026-12-22", extra="", text=TEXT):
    date = f'<meta property="article:published_time" content="{published}">'
    return f"<html>{date if published else ''}{extra}<p>{text}</p></html>"


class Response:
    encoding = "utf-8"
    is_redirect = False

    def __init__(self, url, body, status=200, kind="text/html"):
        self.url, self.body, self.status_code = url, body, status
        self.headers = {"Content-Type": kind}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def iter_content(self, chunk_size, decode_unicode=False):
        yield self.body if decode_unicode else self.body.encode()


@pytest.fixture
def web(monkeypatch):
    """Serve stories and pages. A missing page is a network failure."""
    state = {"stories": [], "pages": {}, "opened": []}
    if hn is None:
        return state  # Each test then fails in its own body.

    def get(url, **_):
        state["opened"].append(url)
        if url not in state["pages"]:
            raise requests.ConnectionError("down")
        page = state["pages"][url]
        return page if isinstance(page, Response) else Response(url, page)

    def read(url, accept):
        if not url.startswith(hn.SEARCH_URL):
            return state["listing"]
        if state["stories"] is None:
            raise OSError("search is down")
        hits = [
            {
                "title": title,
                "url": link,
                "created_at_i": int(state.get("shared", NOW).timestamp()),
            }
            for title, link in state["stories"]
        ]
        return json.dumps({"hits": hits, "nbHits": state.get("total", len(hits))})

    monkeypatch.setattr(hn, "_get", get)
    monkeypatch.setattr("src.article_fetcher._get", get)
    monkeypatch.setattr(hn, "_read", read)
    monkeypatch.setattr(registry, "_read", read)
    monkeypatch.setattr(kv_client, "_kv_request", _MemoryRedis().request)
    monkeypatch.setattr(collection_runner, "_now", lambda: NOW)
    return state


def stories(web, **pages):
    """One on-topic story per page name."""
    web["stories"] = [(f"Claude {name}", f"https://{name}.dev/") for name in pages]
    web["pages"] = {f"https://{name}.dev/": page for name, page in pages.items()}


def reasons():
    items, skipped = hn.discover(START)
    return [item.url for item in items], [story.reason for story in skipped]


def collect(*names):
    sources = registry.morning_adapters()
    chosen = {name: sources[name] for name in names}
    report = collect_digest(NS, NOW, adapters=chosen)
    manifest = collection_runner.read_run(NS, report["run_id"])
    return report, manifest


def listing(*posts):
    cards = [
        {
            "_type": "article",
            "articleType": "news",
            "title": slug,
            "summary": "s",
            "publishedOn": published,
            "slug": {"current": slug},
        }
        for slug, published in posts
    ]
    return f"<html>{json.dumps({'posts': cards})}</html>"


def test_morning_roster_adds_three_sources_to_the_expanded_registry():
    assert hasattr(registry, "morning_adapters")
    added = set(registry.morning_adapters()) - set(registry.expanded_adapters())
    assert added == {"Hacker News", "Anthropic", "Anthropic Engineering"}
    assert len(registry.morning_adapters()) == 22


def test_linked_page_supplies_the_address_date_and_evidence(web):
    stories(web, blog=html("2026-12-21T09:00:00Z"))
    _, manifest = collect("Hacker News")
    seen = manifest["observations"]["Hacker News"]
    assert seen["status"] == "confirmed"
    record = read_revision(NS, seen["revision_ids"][0])
    assert record["canonical_id"] == record["source_url"] == "https://blog.dev/"
    assert record["published_at"] == "2026-12-21T09:00:00+00:00"
    assert record["evidence"] == TEXT.strip()
    assert "Claude" not in record["evidence"]


def test_redirected_link_is_identified_by_the_page_it_reaches(web):
    stories(web, short="")
    web["pages"]["https://short.dev/"] = Response("https://blog.dev/post", html())
    assert reasons()[0] == ["https://blog.dev/post"]


def test_paper_links_share_the_paper_source_address(web):
    abstract = "https://arxiv.org/abs/2612.00123"
    web["stories"] = [
        ("Claude paper", "https://arxiv.org/pdf/2612.00123"),
        ("Claude paper again", "https://huggingface.co/papers/2612.00123"),
    ]
    web["pages"] = {
        abstract: html(None, '<meta name="citation_date" content="2026/12/22">')
    }
    assert reasons() == ([abstract], ["same page as another story"])


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (html(None), "no clear publication date"),
        (html("2020-01-01"), "published before the window"),
        (html("2026-12-29"), "dated after it was shared"),
        (html(text="Short."), "too little readable text"),
        (Response("https://a.dev/", "", 403), "unreadable: HTTP 403"),
        (
            Response("https://a.dev/", "%PDF", kind="application/pdf"),
            "not an HTML page",
        ),
        (Response("https://www.reddit.com/r/x", html()), "discussion page"),
        (
            html(extra='<script>{"@type": "NewsArticle"}</script>'),
            "news report, not a primary source",
        ),
        (
            html(extra='<script>{"@type": ["Article", "NewsArticle"]}</script>'),
            "news report, not a primary source",
        ),
        (
            html(
                None, '<time datetime="2026-12-22"></time><time datetime="2020-01-01">'
            ),
            "no clear publication date",
        ),
    ],
)
def test_unusable_link_is_skipped_with_its_reason(web, page, reason):
    stories(web, a=page, good=html())
    assert reasons() == (["https://good.dev/"], [reason])
    assert collect("Hacker News")[0]["status"] == "confirmed"


def test_posts_without_a_page_and_discussion_links_are_never_opened(web):
    web["stories"] = [
        ("Ask HN: Claude?", None),
        ("Claude thread", "https://x.com/a/status/1"),
        ("Claude internals", "http://localhost/admin"),
        ("A story about gardening", "https://garden.dev/"),
    ]
    urls, skipped = reasons()
    assert urls == [] and skipped[:2] == ["self-post", "discussion page"]
    assert skipped[2] == "unsafe address"
    assert "https://garden.dev/" not in web["opened"]
    assert "https://x.com/a/status/1" not in web["opened"]


@pytest.mark.parametrize("outage", ["search", "truncated", "empty", "stalled", "links"])
def test_outage_never_supports_a_quiet_day(web, outage):
    stories(web, a=html(), b=html())
    if outage == "search":
        web["stories"] = None
    elif outage == "truncated":
        web["total"] = 5
    elif outage == "stalled":
        web["shared"] = NOW - timedelta(hours=30)
    elif outage == "empty":
        web["stories"] = []
    else:
        web["pages"] = {}
    report, manifest = collect("Hacker News")
    assert report["status"] == "incomplete"
    assert quiet_day(manifest) == "failed"


def test_links_refused_without_a_request_do_not_hide_an_outage(web):
    stories(web, a=html(), b=html())
    web["pages"] = {}
    web["stories"] += [
        ("Claude internals", "http://localhost/admin"),
        ("Claude thread", "https://x.com/a/status/1"),
    ]
    report, manifest = collect("Hacker News")
    assert report["status"] == "incomplete"
    assert quiet_day(manifest) == "failed"


def test_skips_are_stored_with_counts_and_a_bounded_sample(web):
    stories(web, **{f"n{number}": html(None) for number in range(25)})
    web["stories"] += [("Ask HN: Claude?", None), ("Claude", "https://good.dev/")]
    web["pages"]["https://good.dev/"] = html()
    _, manifest = collect("Hacker News")
    seen = manifest["observations"]["Hacker News"]
    assert (seen["status"], seen["attempted"], seen["failed"]) == ("confirmed", 1, 0)
    assert seen["skipped"]["counts"] == {
        "self-post": 1,
        "no clear publication date": 25,
    }
    assert len(seen["skipped"]["links"]) == 20
    assert seen["skipped"]["links"][0] == {
        "url": "https://n0.dev/",
        "reason": "no clear publication date",
    }


def test_sources_without_skips_store_no_skip_record(web):
    web["listing"] = listing(("launch", "2026-12-21"))
    web["pages"] = {POST: html()}
    _, manifest = collect("Anthropic")
    seen = manifest["observations"]["Anthropic"]
    assert "skipped" not in seen
    assert "discovered_via" not in read_revision(NS, seen["revision_ids"][0])


@pytest.mark.parametrize(
    ("path", "expected"),
    [("2026/12/22", 22), ("2026/Dec/21", 21), ("2026/13/40", None), ("v/20/1", None)],
)
def test_full_date_in_the_address_is_used_when_the_page_has_none(web, path, expected):
    url = f"https://a.dev/{path}/post"
    web["stories"] = [("Claude post", url)]
    web["pages"] = {url: html(None)}
    items, skipped = hn.discover(START)
    assert [item.published_at.day for item in items] == ([expected] if expected else [])
    assert len(skipped) == (0 if expected else 1)


def test_refused_links_are_skips_and_not_an_outage(web):
    refused = {name: Response(f"https://{name}.dev/", "", 403) for name in "ab"}
    stories(web, **refused)
    report, manifest = collect("Hacker News")
    assert report["status"] == "confirmed"
    assert quiet_day(manifest) == "skipped"


def test_window_with_only_unusable_links_can_be_a_quiet_day(web):
    stories(web, a=html(None), b=html("2020-01-01"))
    report, manifest = collect("Hacker News")
    assert report["status"] == "confirmed"
    assert quiet_day(manifest) == "skipped"


def quiet_day(manifest):
    snapshot = freeze_from_collection_runs(
        NS, NOW, [manifest], expected_sources=["Hacker News"], policy_version="v"
    )
    assert snapshot["inputs"]["revisions"] == []
    return prepare_evidence(
        NS,
        snapshot["id"],
        {},
        collection_complete=set(snapshot["inputs"]["coverage"].values())
        == {"confirmed"},
        assess=lambda _: [],
        draft=lambda _: None,
        v2=False,
        read_delivered_identities=None,
    ).status


def test_anthropic_listing_supplies_recent_posts(web):
    web["listing"] = listing(("launch", "2026-12-21"), ("old", "2026-11-01"))
    web["pages"] = {POST: html()}
    report, manifest = collect("Anthropic")
    assert report["status"] == "confirmed"
    (revision,) = manifest["observations"]["Anthropic"]["revision_ids"]
    assert read_revision(NS, revision)["source_url"] == POST


@pytest.mark.parametrize(
    ("unread", "status"),
    [
        ("2026-12-22", "fetch_failed"),
        ("2026-12-20", "fetch_failed"),
        ("2026-12-19", "confirmed"),
    ],
)
def test_unread_anthropic_post_inside_the_window_is_a_failure(web, unread, status):
    broken = f'{{"publishedOn":"{unread}", broken'
    web["listing"] = listing(("launch", "2026-12-21")) + broken
    web["pages"] = {POST: html()}
    _, manifest = collect("Anthropic")
    assert manifest["observations"]["Anthropic"]["status"] == status


def test_same_post_from_three_sources_counts_once(web):
    web["listing"] = listing(("launch", "2026-12-21"))
    web["stories"] = [("Claude launch", f"{POST}?utm_source=hn")]
    web["pages"] = {POST: html("2026-12-21"), f"{POST}?utm_source=hn": html()}
    _, manifest = collect("Hacker News", "Anthropic", "Anthropic Engineering")
    evidence = {
        revision: decode_evidence(revision, read_revision(NS, revision))
        for seen in manifest["observations"].values()
        for revision in seen["revision_ids"]
    }
    assert {item.canonical_id for item in evidence.values()} == {
        "https://anthropic.com/news/launch"
    }
    assert len(_resolve_events(evidence, ())[0]) == 1


def test_unreadable_date_falls_back_to_the_next_kind(web):
    markup = html("soon", '<time datetime="2026-12-22T08:00:00Z">')
    stories(web, a=markup)
    items, _ = hn.discover(START)
    assert items[0].published_at == datetime(2026, 12, 22, 8, tzinfo=UTC)


def test_large_page_is_read_up_to_the_byte_limit(web, monkeypatch):
    monkeypatch.setattr(hn, "MAX_DOWNLOAD_BYTES", 10)
    stories(web, a=html(), b=html())
    assert reasons()[0] == ["https://a.dev/", "https://b.dev/"]


@pytest.mark.parametrize("found_longer", [True, False])
def test_approved_source_is_kept_over_a_page_found_through_hacker_news(found_longer):
    def item(revision, url, text, **extra):
        return decode_evidence(
            revision,
            {
                "source_url": url,
                "canonical_id": url,
                "published_at": NOW.isoformat(),
                "evidence": f"Introducing the new Claude agent harness\n{text}",
                **extra,
            },
        )

    found = item(
        "a",
        "https://copy.dev/post",
        TEXT * (2 if found_longer else 1),
        discovered_via="Hacker News",
    )
    approved = item("b", POST, TEXT + "More.")
    kept, explained = _resolve_events({"a": found, "b": approved}, ())
    assert list(kept) == ["b"]
    assert explained["a"] == {"reason": "duplicate-event", "matched": "b"}


def test_invalid_discovery_marker_is_rejected():
    record = {
        "source_url": POST,
        "published_at": NOW.isoformat(),
        "evidence": TEXT,
        "discovered_via": 1,
    }
    with pytest.raises(ValueError, match="discovery"):
        decode_evidence("a", record)


def test_naive_window_and_excess_links_are_rejected(web, monkeypatch):
    with pytest.raises(ValueError, match="timezone"):
        hn.read_linked_pages(datetime(2026, 12, 20), None)
    stories(web, a=html(), b=html())
    monkeypatch.setattr(hn, "_MAX_LINKS", 1)
    with pytest.raises(ValueError, match="Too many"):
        hn.discover(START)
