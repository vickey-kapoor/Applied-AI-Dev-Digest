import importlib.util
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest


NOW = datetime(2026, 12, 15, tzinfo=timezone(timedelta(hours=-6)))


def collector():
    assert importlib.util.find_spec("src.source_collection"), (
        "Source collector is missing"
    )
    from src import source_collection

    return source_collection


def test_collection_stores_primary_evidence_and_returns_confirmed_observation():
    module = collector()
    url = "https://example.org/releases?utm_source=newsletter"
    items = (
        module.SourceItem(url, NOW),
        module.SourceItem(url, NOW, "release:second"),
    )
    checkpoint = '{"cursor":"before","fetched_at":"2026-12-14T12:00:00+00:00"}'
    fetch = Mock(return_value=module.SourcePage(items, "after"))
    with (
        patch.object(module, "read_checkpoint", return_value=checkpoint),
        patch.object(module, "save_collection", return_value=["one", "two"]) as save,
        patch.object(
            module, "fetch_article_with_provenance", return_value=("Evidence", "direct")
        ) as evidence,
    ):
        result = module.collect_source("shadow", "releases", NOW, fetch)

    fetch.assert_called_once_with("before")
    evidence.assert_called_with(url, allow_reader=False)
    assert result.observed_at == NOW and result.observed_at.tzinfo is timezone.utc
    assert result.status == "confirmed"
    assert result.revision_ids == ("one", "two")
    assert result.attempted == 2 and result.failed == 0
    namespace, source, expected, observed_at, cursor, candidates = save.call_args.args
    assert (namespace, source, expected, observed_at, cursor) == (
        "shadow",
        "releases",
        checkpoint,
        result.observed_at,
        "after",
    )
    assert candidates[0].canonical_id == "https://example.org/releases"
    assert candidates[0].source_url == url and candidates[0].evidence == "Evidence"
    assert candidates[1].canonical_id == "release:second"


def test_empty_success_source_failure_and_superseded_write_are_distinct():
    module = collector()
    with (
        patch.object(module, "read_checkpoint", return_value=None),
        patch.object(module, "save_collection", side_effect=[[], None]) as save,
    ):
        empty = Mock(return_value=module.SourcePage((), None))
        failed = Mock(side_effect=OSError("private diagnostics"))
        assert module.collect_source("shadow", "feed", NOW, empty).status == "confirmed"
        result = module.collect_source("shadow", "feed", NOW, failed)
        assert result.status == "fetch_failed" and "private" not in repr(result)
        assert (
            module.collect_source("shadow", "feed", NOW, empty).status == "superseded"
        )
        assert save.call_count == 2


def test_missing_primary_evidence_leaves_checkpoint_untouched():
    module = collector()
    items = (
        module.SourceItem("https://example.org/good", NOW),
        module.SourceItem("https://example.org/missing", NOW),
        module.SourceItem("http://localhost/private", NOW),
        module.SourceItem("https://example.org/no-date", NOW.replace(tzinfo=None)),
    )
    with (
        patch.object(module, "read_checkpoint", return_value=None),
        patch.object(module, "save_collection") as save,
        patch.object(
            module,
            "fetch_article_with_provenance",
            side_effect=[("Original text", "direct"), ("", "none")],
        ) as evidence,
    ):
        result = module.collect_source(
            "shadow", "feed", NOW, lambda _: module.SourcePage(items, "after")
        )

    assert (result.status, result.attempted, result.failed) == ("evidence_failed", 4, 3)
    assert result.revision_ids == ()
    assert evidence.call_count == 2
    save.assert_not_called()


def test_bad_collection_time_or_storage_failure_is_visible():
    module = collector()
    with patch.object(
        module, "read_checkpoint", side_effect=OSError("Redis unavailable")
    ):
        fetch = Mock()
        with pytest.raises(ValueError, match="timezone"):
            module.collect_source("shadow", "feed", NOW.replace(tzinfo=None), fetch)
        with pytest.raises(OSError, match="Redis unavailable"):
            module.collect_source("shadow", "feed", NOW, fetch)
        fetch.assert_not_called()


def test_collection_disables_optional_article_proxy():
    module = collector()
    from src import article_fetcher

    response = Mock(status_code=403, headers={"cf-mitigated": "challenge"})
    context = Mock()
    context.__enter__ = Mock(return_value=response)
    context.__exit__ = Mock()
    with (
        patch.object(article_fetcher, "_get", return_value=context),
        patch.object(article_fetcher, "_fetch_via_reader") as proxy,
    ):
        assert module.fetch_article_with_provenance(
            "https://example.org/challenge", allow_reader=False
        ) == ("", "none")
        proxy.assert_not_called()
