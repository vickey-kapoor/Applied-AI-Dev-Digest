"""Offline replay of the expanded registry against the real collection store logic."""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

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
        with pytest.raises(ValueError):
            adapter(START, None)
    monkeypatch.setattr(registry, "_github_release_rows", lambda *_: [])
    with pytest.raises(ValueError, match="timezone"):
        adapter(START.replace(tzinfo=None), None)


def test_missing_paper_publication_date_is_source_validation_error(monkeypatch):
    registry = registry_module()
    adapter = registry.expanded_adapters()["HF Papers"]
    monkeypatch.setattr(
        registry,
        "_rows",
        lambda *_: [dict(PAPER, publishedAt=None)],
    )
    with pytest.raises(ValueError, match="publication date"):
        adapter(START, None)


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
