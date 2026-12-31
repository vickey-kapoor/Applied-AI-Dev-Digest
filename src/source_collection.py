"""Collect one source for the prepared-digest pipeline."""

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from src.article_fetcher import fetch_article_with_provenance
from src.collection_store import (
    Candidate,
    read_checkpoint,
    save_collection,
    save_revisions,
)
from src.failure_notes import note
from src.grounding import canonicalize_url
from src.url_guard import UnsafeUrlError, check_url_shape

_MAX_SKIP_LINKS = 20
_MAX_SKIP_URL = 300


@dataclass(frozen=True)
class SourceItem:
    """A primary article URL with its source-provided publication time and ID."""

    url: str
    published_at: datetime
    identity: str | None = None
    # The discussion site that led here. Unset for an approved publisher.
    discovered_via: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class ChangelogEntry(SourceItem):
    """One entry parsed directly from an official page shared by many changes."""

    body: str = ""


@dataclass(frozen=True)
class Skipped:
    """A discovered link that supplied no evidence, and why."""

    url: str
    reason: str


@dataclass(frozen=True)
class SourcePage:
    """A complete fetch from a source adapter. Adapters raise on partial fetches."""

    items: tuple[SourceItem, ...]
    cursor: str | None
    skipped: tuple[Skipped, ...] = ()


@dataclass(frozen=True)
class CollectionResult:
    source: str
    observed_at: datetime
    status: Literal[
        "confirmed",
        "degraded",
        "fetch_failed",
        "evidence_failed",
        "storage_failed",
        "superseded",
    ]
    revision_ids: tuple[str, ...] = ()
    attempted: int = 0
    failed: int = 0
    # Counts and samples of discovered links left out. Never affects the status.
    skipped: dict | None = None


def _skip_record(skipped: tuple[Skipped, ...]) -> dict | None:
    if not skipped:
        return None
    return {
        "counts": dict(Counter(link.reason for link in skipped)),
        "links": [
            {"url": link.url[:_MAX_SKIP_URL], "reason": link.reason}
            for link in skipped
            if link.url
        ][:_MAX_SKIP_LINKS],
    }


def collect_source(
    namespace: str,
    source: str,
    observed_at: datetime,
    fetch_page: Callable[[str | None], SourcePage],
) -> CollectionResult:
    """Fetch one source and advance its checkpoint only after complete evidence.

    An unreadable article degrades the source: readable articles are stored,
    but the checkpoint stays put so the next sweep tries the missing one again.
    An unsafe or undated entry discredits the listing and stores nothing.

    The caller supplies an adapter from the approved source registry. The
    collector fetches primary article text directly and never uses feed
    snippets as evidence. Storage errors propagate for operational recovery.
    """
    if observed_at.utcoffset() is None:
        raise ValueError("Collection time must include a timezone")
    observed_at = observed_at.astimezone(timezone.utc)
    checkpoint = read_checkpoint(namespace, source)
    cursor = None if checkpoint is None else json.loads(checkpoint)["cursor"]
    try:
        page = fetch_page(cursor)
    except (OSError, ValueError) as error:
        note(error, source)
        return CollectionResult(source, observed_at, "fetch_failed")

    candidates = []
    failed = unreadable = 0
    for item in page.items:
        url = item.url.strip()
        try:
            check_url_shape(url)
        except UnsafeUrlError:
            failed += 1
            continue
        if item.published_at.utcoffset() is None:
            failed += 1
            continue
        if isinstance(item, ChangelogEntry):
            from src.constants import (
                ANTHROPIC_RELEASE_NOTES_SOURCE,
                ANTHROPIC_RELEASE_NOTES_URL,
                OPENAI_CHANGELOG_SOURCE,
                OPENAI_CHANGELOG_URL,
            )

            if (source, url) not in {
                (OPENAI_CHANGELOG_SOURCE, OPENAI_CHANGELOG_URL),
                (ANTHROPIC_RELEASE_NOTES_SOURCE, ANTHROPIC_RELEASE_NOTES_URL),
            } or not item.identity:
                failed += 1
                continue
            evidence, method = item.body, "direct"
        else:
            evidence, method = fetch_article_with_provenance(url, allow_reader=False)
        if not evidence.strip() or method != "direct":
            failed += 1
            unreadable += 1
            continue
        candidates.append(
            Candidate(
                canonical_id=(item.identity or "").strip() or canonicalize_url(url),
                source_url=url,
                published_at=item.published_at,
                extraction_method=method,
                evidence=evidence,
                discovered_via=item.discovered_via,
            )
        )

    attempted = len(page.items)
    skipped = _skip_record(page.skipped)
    if failed and failed == unreadable and candidates:
        saved = save_revisions(namespace, candidates)
        return CollectionResult(
            source, observed_at, "degraded", tuple(saved), attempted, failed, skipped
        )
    if failed:
        return CollectionResult(
            source,
            observed_at,
            "evidence_failed",
            attempted=attempted,
            failed=failed,
            skipped=skipped,
        )

    revisions = save_collection(
        namespace, source, checkpoint, observed_at, page.cursor, candidates
    )
    if revisions is None:
        return CollectionResult(source, observed_at, "superseded", attempted=attempted)
    return CollectionResult(
        source, observed_at, "confirmed", tuple(revisions), attempted, skipped=skipped
    )
