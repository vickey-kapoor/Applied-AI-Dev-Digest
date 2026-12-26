"""The archived winner must identify the source cited by the delivered brief."""

from unittest.mock import patch

import pytest

from src import archive_batch, digest_archive
from tests.test_digest_archive import BATCH, CANDIDATE, DAY, RAW, URL


def test_archive_refuses_unrelated_winning_source():
    unrelated = dict(CANDIDATE, canonical_url="https://example.org/other")
    decoy = dict(CANDIDATE, id="d" * 64)
    batch = {
        **BATCH,
        "entry": dict(BATCH["entry"], papers_fetched=2),
        "candidates": [unrelated, decoy],
    }
    files = digest_archive.bootstrap(RAW)
    with pytest.raises(ValueError):
        digest_archive.append_day(files, **batch)


def test_staging_refuses_different_source_query_before_writing():
    unrelated = dict(CANDIDATE, canonical_url=URL + "?version=2")
    batch = {**BATCH, "candidates": [unrelated]}
    with patch.object(archive_batch, "kv_set_if_absent") as write:
        with pytest.raises(ValueError):
            archive_batch.enqueue_day("test", DAY, **batch)
        write.assert_not_called()


def test_archive_accepts_equivalent_winning_source():
    equivalent = dict(CANDIDATE, canonical_url=URL + "/?utm_source=feed#notes")
    batch = {**BATCH, "candidates": [equivalent]}
    with patch.object(archive_batch, "kv_set_if_absent", return_value=True) as write:
        archive_batch.enqueue_day("test", DAY, **batch)
        write.assert_called_once()
    files = digest_archive.append_day(digest_archive.bootstrap(RAW), **batch)
    assert digest_archive.append_day(files, **batch) == files
