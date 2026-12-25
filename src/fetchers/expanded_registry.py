"""Opt-in shadow sources. No registration, network or storage work at import."""

import json
import re
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import quote

from src.article_fetcher import _get
from src.collection_runner import SourceAdapter
from src.constants import (
    ANTHROPIC_RELEASE_NOTES_SOURCE,
    ANTHROPIC_RELEASE_NOTES_URL,
    GITHUB_REPOS,
    OPENAI_CHANGELOG_SOURCE,
    OPENAI_CHANGELOG_URL,
)
from src.fetchers import anthropic_release_notes_fetcher as anthropic
from src.fetchers import openai_changelog_fetcher as openai
from src.fetchers.blog_adapter import curated_blog_adapters
from src.fetchers.github_fetcher import GITHUB_API_BASE, PRERELEASE_TAG
from src.fetchers.huggingface_fetcher import HF_DAILY_PAPERS_URL
from src.source_collection import ChangelogEntry, SourceItem, SourcePage

_MAX_BYTES = 2_000_000
_MAX_ITEMS = 100
_OPENAI_CANONICAL = "https://developers.openai.com/api/docs/changelog"


def _read(url: str, accept: str) -> str:
    """Use guarded requests and refuse redirects to a different listing."""
    body = bytearray()
    with _get(url, accept=accept) as response:
        documented_redirect = (
            url == OPENAI_CHANGELOG_URL and response.url == _OPENAI_CANONICAL
        )
        if response.status_code != 200 or (
            response.url != url and not documented_redirect
        ):
            raise ValueError("Unconfirmed source endpoint")
        for chunk in response.iter_content(chunk_size=65536):
            body.extend(chunk)
            if len(body) > _MAX_BYTES:
                raise ValueError("Listing exceeds byte limit")
    return body.decode("utf-8")


def _rows(url: str) -> list[dict]:
    rows = json.loads(_read(url, "application/json"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid listing")
    return rows


def _published(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("Missing publication date")
    stamp = datetime.fromisoformat(raw)
    if stamp.utcoffset() is None:
        raise ValueError("Missing publication timezone")
    return stamp.astimezone(timezone.utc)


def _page(start: datetime, cursor: str | None, items: list[SourceItem]) -> SourcePage:
    if start.utcoffset() is None:
        raise ValueError("Missing lookback timezone")
    unique: dict[str, SourceItem] = {}
    for item in items:
        if item.published_at < start:
            continue
        key = item.identity or item.url
        if key in unique and unique[key] != item:
            raise ValueError("Ambiguous source identity")
        unique[key] = item
    if len(unique) > _MAX_ITEMS:
        raise ValueError("Source exceeds replay limit")
    return SourcePage(tuple(unique.values()), cursor)


def _papers(start: datetime, cursor: str | None) -> SourcePage:
    # Daily lists are discovery only. Use arXiv publication, never listing time.
    if start.utcoffset() is None:
        raise ValueError("Missing lookback timezone")
    first = start.astimezone(timezone.utc).date()
    items: list[SourceItem] = []
    for offset in range(4):  # inclusive 72-hour collection window
        day = first + timedelta(days=offset)
        for row in _rows(f"{HF_DAILY_PAPERS_URL}?date={day}"):
            paper = row.get("paper")
            pid = paper.get("id") if isinstance(paper, dict) else None
            if not isinstance(pid, str) or not re.fullmatch(
                r"[0-9]{4}\.[0-9]{4,5}(?:v[1-9][0-9]*)?", pid
            ):
                raise ValueError("Invalid paper identity")
            items.append(
                SourceItem(
                    f"https://arxiv.org/abs/{pid}", _published(row.get("publishedAt"))
                )
            )
    return _page(start, cursor, items)


def _releases(repo: str, start: datetime, cursor: str | None) -> SourcePage:
    rows = []
    for page in range(1, 5):
        batch = _rows(f"{GITHUB_API_BASE}/{repo}/releases?per_page=30&page={page}")
        rows.extend(batch)
        if len(batch) < 30 or all(
            _published(row.get("published_at")) < start for row in batch
        ):
            break
    else:
        raise ValueError("Release listing may be incomplete")
    items: list[SourceItem] = []
    for row in rows:
        if (
            type(row.get("draft")) is not bool
            or type(row.get("prerelease")) is not bool
        ):
            raise ValueError("Missing release status")
        if row["draft"] or row["prerelease"]:
            continue
        tag = row.get("tag_name")
        if not isinstance(tag, str) or not tag.strip() or tag in (".", ".."):
            raise ValueError("Missing release tag")
        # Preserve the existing GitHub fetcher's release eligibility rules.
        body = row.get("body")
        if body is not None and not isinstance(body, str):
            raise ValueError("Invalid release body")
        if (
            PRERELEASE_TAG.search(tag)
            or re.fullmatch(r"b\d+", tag)
            or re.fullmatch(r"v?\d+\.\d+\.[1-9]\d*", tag)
            or len((body or "").strip()) < 200
        ):
            continue
        url = f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}"
        items.append(SourceItem(url, _published(row.get("published_at"))))
    return _page(start, cursor, items)


def _changes(url: str, start: datetime, cursor: str | None) -> SourcePage:
    parser: openai._ChangelogParser | anthropic._ReleaseNotesParser
    if url == OPENAI_CHANGELOG_URL:
        parser = openai._ChangelogParser()
        prefix, slug = "openai-changelog", openai._slug
    else:
        parser = anthropic._ReleaseNotesParser()
        prefix, slug = "anthropic-release-notes", anthropic._slug
    markup = _read(url, "text/html")
    parser.feed(markup)
    parser.close()
    if not parser.entries or "</html>" not in markup.lower():
        raise ValueError("Incomplete changelog")
    items: list[SourceItem] = []
    for entry in parser.entries:
        stamp = entry["published"]
        identity = f"{prefix}:{stamp.date().isoformat()}:{slug(entry['title'])}"
        # Model and endpoint names can appear only in this entry's badges.
        lines = []
        if entry.get("category"):
            lines.append(f"Change type: {entry['category']}")
        if entry.get("tags"):
            lines.append(f"Affects: {', '.join(entry['tags'])}")
        lines.append(entry["body"])
        items.append(ChangelogEntry(url, stamp, identity, "\n".join(lines)))
    return _page(start, cursor, items)


def expanded_adapters() -> dict[str, SourceAdapter]:
    """Return a fresh registry without changing the scheduled blog defaults."""
    sources = curated_blog_adapters()
    sources["HF Papers"] = _papers
    sources[OPENAI_CHANGELOG_SOURCE] = partial(_changes, OPENAI_CHANGELOG_URL)
    sources[ANTHROPIC_RELEASE_NOTES_SOURCE] = partial(
        _changes, ANTHROPIC_RELEASE_NOTES_URL
    )
    for repo in GITHUB_REPOS:
        sources[f"GitHub:{repo}"] = partial(_releases, repo)
    return sources
