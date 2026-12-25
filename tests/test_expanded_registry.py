"""Offline replay of the expanded registry against the real collection store logic."""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
import requests

from src import (
    collection_runner,
    kv_client,
    phase4_prepare,
    shadow_live_review,
    source_collection,
)
from src.collect_digest import collect_digest
from src.collection_store import read_checkpoint
from src.constants import (
    ANTHROPIC_RELEASE_NOTES_SOURCE,
    ANTHROPIC_RELEASE_NOTES_URL,
    BLOG_FEEDS,
    GITHUB_REPOS,
    OPENAI_CHANGELOG_SOURCE,
    OPENAI_CHANGELOG_URL,
)
from src.fetchers.github_fetcher import GITHUB_API_BASE
from src.fetchers.huggingface_fetcher import HF_DAILY_PAPERS_URL
from src.shadow_collection import SHADOW_NAMESPACE as NS
from src.shadow_rehearsal import _MemoryRedis
from src.source_collection import SourcePage

SLOT = datetime(2026, 12, 21, 10, 30, tzinfo=UTC)
START = SLOT - timedelta(hours=72)
REPO = GITHUB_REPOS[0]
RELEASE = {
    "draft": False,
    "prerelease": False,
    "published_at": SLOT.isoformat(),
    "body": "x" * 200,
}
BOUNDARY = START + timedelta(minutes=30)
PAPER = {"paper": {"id": "2612.00123"}, "publishedAt": BOUNDARY.isoformat()}


def registry_module():
    """Allow baseline discovery before asserting the adapter contract."""
    assert importlib.util.find_spec("src.fetchers.expanded_registry") is not None
    from src.fetchers import expanded_registry

    return expanded_registry


def test_changelog_preserves_model_badges_without_neighboring_entries(monkeypatch):
    from tests.test_openai_changelog_fetcher import PAGE

    registry = registry_module()
    monkeypatch.setattr(registry, "_read", lambda *_: PAGE)
    page = registry.expanded_adapters()[OPENAI_CHANGELOG_SOURCE](
        datetime(2026, 9, 1, tzinfo=UTC), None
    )
    assert len(page.items) == 2
    feature, fix = page.items
    assert "Affects: gpt-6.1-sol, v1/responses" in feature.body
    assert "Change type: Fix\nAffects: gpt-6-sol\nFixed a bug" in fix.body
    assert "v1/responses" not in fix.body
    assert "image encoding" not in feature.body


def test_release_filters_keep_substantive_major_and_minor_changes(monkeypatch):
    registry = registry_module()
    rows = [
        dict(RELEASE, tag_name=tag)
        for tag in ("b8671", "v0.33.0rc3", "v1.2.1", "1.3.10", "v2.0.0", "v2.1.0")
    ]
    rows.extend(
        [
            dict(RELEASE, tag_name="v3", body=" " + "x" * 199),
            dict(RELEASE, tag_name="v4", body=None),
            dict(RELEASE, tag_name="v5", draft=True),
            dict(RELEASE, tag_name="v6", prerelease=True),
        ]
    )
    monkeypatch.setattr(registry, "_github_release_rows", lambda _repo, _start: rows)
    page = registry.expanded_adapters()[f"GitHub:{REPO}"](START, None)
    assert [item.url.rsplit("/", 1)[1] for item in page.items] == ["v2.0.0", "v2.1.0"]


def test_collection_retry_and_review_use_same_sources(monkeypatch):
    registry = registry_module()
    store = _MemoryRedis()
    monkeypatch.setattr(kv_client, "_kv_request", store.request)
    monkeypatch.setattr(collection_runner, "_now", lambda: SLOT)
    monkeypatch.setattr(
        registry,
        "curated_blog_adapters",
        lambda: {name: lambda *_: SourcePage((), None) for name in BLOG_FEEDS},
    )
    sources = registry.expanded_adapters()
    assert len(sources) == len(BLOG_FEEDS) + len(GITHUB_REPOS) + 3
    fail = True
    pages = []

    def read(url, accept):
        pages.append(url)
        if url == ANTHROPIC_RELEASE_NOTES_URL:
            return "<html><h3>December 20, 2026</h3><ul><li>First change.</li><li>Second change.</li></ul></html>"
        if url == OPENAI_CHANGELOG_URL:
            return """<html><h3 class="_ChangelogSectionTitle_">December, 2026</h3>
                <div class="_Badge_" data-variant="outline">Dec 19</div>
                <div class="_ChangelogMarkdown_">Third change.</div></html>"""
        if url.startswith(registry.HF_DAILY_PAPERS_URL):
            if fail and url.endswith("2026-12-19"):
                raise OSError("incomplete")
            return json.dumps(
                [
                    PAPER,
                    {"paper": {"id": "2612.00124"}, "publishedAt": START.isoformat()},
                ]
            )
        if f"/{REPO}/" in url:
            return json.dumps(
                [dict(RELEASE, tag_name=t) for t in ("v1.0", "v2.0", "v2.0-rc1")]
            )
        return "[]"

    monkeypatch.setattr(registry, "_read", read)
    monkeypatch.setattr(
        registry,
        "_github_release_rows",
        lambda repo, _start: (
            [dict(RELEASE, tag_name=tag) for tag in ("v1.0", "v2.0", "v2.0-rc1")]
            if repo == REPO
            else []
        ),
    )
    fetched = []

    def direct(url, *, allow_reader):
        assert not allow_reader
        fetched.append(url)
        return "Direct source text.", "direct"

    monkeypatch.setattr(source_collection, "fetch_article_with_provenance", direct)
    failed = collect_digest(NS, SLOT, adapters=sources)
    assert failed["status"] == "incomplete"
    assert failed["sources"]["HF Papers"]["status"] == "fetch_failed"
    assert read_checkpoint(NS, "HF Papers") is None
    assert failed["sources"][ANTHROPIC_RELEASE_NOTES_SOURCE]["attempted"] == 2
    assert failed["sources"][OPENAI_CHANGELOG_SOURCE]["attempted"] == 1
    assert failed["sources"][f"GitHub:{REPO}"]["attempted"] == 2
    fail = False
    retry = collect_digest(NS, SLOT, adapters=sources)
    assert retry["status"] == "confirmed"
    assert pages.count(OPENAI_CHANGELOG_URL) == 1
    assert fetched.count("https://arxiv.org/abs/2612.00123") == 1
    assert len(fetched) == 4
    cutoff = SLOT + timedelta(minutes=30)
    pool, coverage = shadow_live_review._collect_pool(cutoff, adapters=sources)
    assert coverage == dict.fromkeys(sources, "confirmed")
    assert len(pool) == 6
    assert min(item.published_at for item in pool) == BOUNDARY
    assert len({item.canonical_id for item in pool}) == 6
    assert {
        item.text for item in pool if item.source_url == ANTHROPIC_RELEASE_NOTES_URL
    } == {"First change.", "Second change."}
    with pytest.raises(ValueError, match="configuration differs"):
        collect_digest(NS, SLOT, adapters={"other": lambda *_: SourcePage((), None)})


def test_reject_bad_and_incomplete_listings(monkeypatch):
    registry = registry_module()
    sources = registry.expanded_adapters()
    monkeypatch.setattr(registry, "_read", lambda *_: "<html>redesigned</html>")
    with pytest.raises(ValueError):
        sources[OPENAI_CHANGELOG_SOURCE](START, None)
    for payload in (
        {},
        [None],
        [dict(PAPER, publishedAt="2026-12-21")],
        [dict(PAPER, paper={"id": "../unsafe"})],
    ):
        monkeypatch.setattr(
            registry, "_read", lambda *_, payload=payload: json.dumps(payload)
        )
        with pytest.raises(ValueError):
            sources["HF Papers"](START, None)
    with pytest.raises(ValueError, match="registry"):
        phase4_prepare.prepare(
            "process", SLOT, {}, frozenset(), lambda: SLOT, adapters={}
        )


def test_untrusted_entry_cannot_supply_text_for_another_source(monkeypatch):
    assert hasattr(source_collection, "ChangelogEntry")
    monkeypatch.setattr(source_collection, "read_checkpoint", lambda *_: None)
    item = source_collection.ChangelogEntry(
        OPENAI_CHANGELOG_URL, SLOT, "fake", "Not an official release"
    )
    result = source_collection.collect_source(
        NS, "HF Papers", SLOT, lambda _: SourcePage((item,), None)
    )
    assert result.status == "evidence_failed"


def test_preparation_uses_explicit_source_set(monkeypatch):
    registry = registry_module()
    adapters = registry.expanded_adapters()
    observed = {}

    def state(*args, **kwargs):
        observed.update(kwargs["sources"])
        raise RuntimeError("stop before storage")

    monkeypatch.setattr(phase4_prepare, "_state", state)
    with pytest.raises(RuntimeError, match="stop before storage"):
        phase4_prepare.prepare(
            "process", SLOT, {}, frozenset(), lambda: SLOT, adapters=adapters
        )
    assert observed == adapters


@pytest.mark.parametrize(
    "requested,final",
    [
        (OPENAI_CHANGELOG_URL, "https://developers.openai.com/api/docs/changelog"),
        (ANTHROPIC_RELEASE_NOTES_URL, ANTHROPIC_RELEASE_NOTES_URL),
        (HF_DAILY_PAPERS_URL, HF_DAILY_PAPERS_URL),
        (GITHUB_API_BASE, GITHUB_API_BASE),
    ],
)
def test_listing_accepts_only_expected_final_url(monkeypatch, requested, final):
    registry = registry_module()
    request = MagicMock()
    response = request.return_value.__enter__.return_value
    response.status_code = 200
    response.url = final
    response.iter_content.return_value = [b"listing"]
    monkeypatch.setattr(registry, "_get", request)
    assert registry._read(requested, "text/html") == "listing"
    for unexpected in (
        final + "/unrelated",
        "https://developers.openai.com.example/api/docs/changelog",
    ):
        response.url = unexpected
        with pytest.raises(ValueError, match="Unconfirmed"):
            registry._read(requested, "text/html")
    response.iter_content.assert_called_once()
    response.url = requested
    response.iter_content.return_value = [b"x" * registry._MAX_BYTES, b"x"]
    with pytest.raises(ValueError, match="byte limit"):
        registry._read(requested, "text/html")


def test_invalid_release_metadata_never_claims_empty_success(monkeypatch):
    registry = registry_module()
    adapter = registry.expanded_adapters()[f"GitHub:{REPO}"]
    for invalid in (
        {"draft": None},
        {"tag_name": ".."},
        {"body": []},
        {"published_at": None},
    ):
        row = dict(RELEASE, tag_name="v2.0")
        row.update(invalid)
        monkeypatch.setattr(registry, "_github_release_rows", lambda *_, row=row: [row])
        with pytest.raises((TypeError, ValueError)):
            adapter(START, None)
    monkeypatch.setattr(registry, "_github_release_rows", lambda *_: [])
    with pytest.raises(ValueError, match="timezone"):
        adapter(START.replace(tzinfo=None), None)


def test_paper_bounds_and_conflicting_dates(monkeypatch):
    registry = registry_module()
    adapter = registry.expanded_adapters()["HF Papers"]
    with pytest.raises(ValueError, match="timezone"):
        adapter(START.replace(tzinfo=None), None)
    old = dict(PAPER, publishedAt=(START - timedelta(seconds=1)).isoformat())
    monkeypatch.setattr(registry, "_rows", lambda *_: [old])
    assert adapter(START, None).items == ()
    monkeypatch.setattr(
        registry, "_rows", lambda *_: [PAPER, dict(PAPER, publishedAt=SLOT.isoformat())]
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        adapter(START, None)
    rows = [dict(PAPER, paper={"id": f"2612.{n:05}"}) for n in range(101)]
    monkeypatch.setattr(registry, "_rows", lambda *_: rows)
    with pytest.raises(ValueError, match="replay limit"):
        adapter(START, None)


class FakeReleaseResponse:
    def __init__(self, rows, next_url=None):
        self.status_code = 200
        self.is_redirect = False
        self.links = {"next": {"url": next_url}} if next_url else {}
        self._chunks = [json.dumps(rows).encode()]
        self.closed = False

    def iter_content(self, chunk_size):
        return iter(self._chunks)

    def close(self):
        self.closed = True


def test_release_pagination_finds_recent_publication_after_old_page(monkeypatch):
    registry = registry_module()
    monkeypatch.setenv(
        getattr(registry, "_RELEASES_TOKEN_ENV", "SHADOW_GITHUB_RELEASES_TOKEN"),
        "test-token",
    )
    page_size = getattr(registry, "_RELEASES_PER_PAGE", 100)
    old_rows = [
        dict(
            RELEASE,
            tag_name=f"old-{index}",
            published_at=(START - timedelta(days=1)).isoformat(),
        )
        for index in range(page_size)
    ]
    recent = dict(RELEASE, tag_name="v9.2.0", published_at=SLOT.isoformat())
    next_url = "https://api.github.com/repositories/123/releases?page=2&per_page=100"
    responses = [FakeReleaseResponse(old_rows, next_url), FakeReleaseResponse([recent])]
    observed = []

    def old_listing_reader(url, _accept):
        if "page=1" in url:
            return json.dumps(old_rows[:30])
        if "page=2" in url:
            return json.dumps([recent])
        return "[]"

    monkeypatch.setattr(registry, "_read", old_listing_reader)

    def get(url, **kwargs):
        observed.append((url, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(requests, "get", get)
    adapter = registry.expanded_adapters()[f"GitHub:{REPO}"]
    page = adapter(START, None)
    assert [item.url.rsplit("/", 1)[1] for item in page.items] == ["v9.2.0"]
    assert [entry[0] for entry in observed] == [
        registry._release_page_url(REPO, 1),
        registry._release_page_url(REPO, 2),
    ]
    assert all(entry[1]["allow_redirects"] is False for entry in observed)


def test_release_pagination_fails_closed_at_page_and_byte_limits(monkeypatch):
    registry = registry_module()
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    next_url = "https://api.github.com/repositories/123/releases?page=2&per_page=100"
    response = FakeReleaseResponse([dict(RELEASE, tag_name="v1")], next_url)
    monkeypatch.setattr(requests, "get", lambda *_a, **_k: response)
    monkeypatch.setattr(registry, "_MAX_RELEASE_PAGES", 1)
    with pytest.raises(ValueError, match="page limit"):
        registry._github_release_rows(REPO, START)
    assert response.closed

    oversized = FakeReleaseResponse([])
    oversized._chunks = [b"x" * (registry._MAX_RELEASE_PAGE_BYTES + 1)]
    monkeypatch.setattr(registry, "_MAX_RELEASE_PAGES", 100)
    monkeypatch.setattr(requests, "get", lambda *_a, **_k: oversized)
    with pytest.raises(ValueError, match="byte limit"):
        registry._github_release_rows(REPO, START)


def test_release_pagination_probes_after_full_terminal_page(monkeypatch):
    registry = registry_module()
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    responses = [
        FakeReleaseResponse(
            [dict(RELEASE, tag_name=f"v{index}") for index in range(100)]
        ),
        FakeReleaseResponse([]),
    ]
    urls = []

    def get(url, **kwargs):
        urls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(requests, "get", get)
    assert len(registry._github_release_rows(REPO, START)) == 100
    assert urls == [
        registry._release_page_url(REPO, 1),
        registry._release_page_url(REPO, 2),
    ]


def test_release_pagination_rejects_redirects_and_untrusted_links(monkeypatch):
    registry = registry_module()
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "secret-token")
    redirect = FakeReleaseResponse([])
    redirect.status_code = 302
    redirect.is_redirect = True
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return redirect

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(ValueError, match="unavailable"):
        registry._github_release_rows(REPO, START)
    assert redirect.closed
    assert len(calls) == 1
    assert calls[0][1]["headers"]["Authorization"] == "Bearer secret-token"

    hostile = FakeReleaseResponse(
        [dict(RELEASE, tag_name="v1")],
        "https://example.invalid/repos/owner/repo/releases?per_page=100&page=2",
    )
    hostile_urls = []

    def hostile_get(url, **_kwargs):
        hostile_urls.append(url)
        return hostile

    monkeypatch.setattr(requests, "get", hostile_get)
    with pytest.raises(ValueError, match="pagination URL"):
        registry._github_release_rows(REPO, START)
    assert hostile.closed
    assert hostile_urls == [registry._release_page_url(REPO, 1)]


def test_release_pagination_requires_sequential_pages(monkeypatch):
    registry = registry_module()
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    response = FakeReleaseResponse(
        [dict(RELEASE, tag_name="v1")],
        "https://api.github.com/repositories/123/releases?per_page=100&page=3",
    )
    monkeypatch.setattr(requests, "get", lambda *_a, **_k: response)
    with pytest.raises(ValueError, match="pagination URL"):
        registry._github_release_rows(REPO, START)
