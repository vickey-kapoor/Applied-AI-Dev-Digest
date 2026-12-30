"""Opt-in shadow sources. No registration, network or storage work at import."""

import json
import os
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.parse import parse_qs, quote, urlsplit

import requests

from src.article_fetcher import _get
from src.collection_runner import SourceAdapter
from src.constants import (
    ANTHROPIC_LISTINGS,
    ANTHROPIC_RELEASE_NOTES_SOURCE,
    ANTHROPIC_RELEASE_NOTES_URL,
    GITHUB_REPOS,
    OPENAI_CHANGELOG_SOURCE,
    OPENAI_CHANGELOG_URL,
)
from src.fetchers import anthropic_release_notes_fetcher as anthropic
from src.fetchers import openai_changelog_fetcher as openai
from src.fetchers.anthropic_fetcher import parse_listing
from src.fetchers.blog_adapter import curated_blog_adapters
from src.fetchers.github_fetcher import GITHUB_API_BASE, PRERELEASE_TAG
from src.fetchers.huggingface_fetcher import HF_DAILY_PAPERS_URL
from src.source_collection import ChangelogEntry, SourceItem, SourcePage

_MAX_BYTES = 2_000_000
_MAX_ITEMS = 100
_PAPERS_PER_DAY = 100  # The API returns 50 by default and rejects more than 100.
_MAX_RELEASE_PAGES = 100
_RELEASES_PER_PAGE = 100
_MAX_RELEASE_PAGE_BYTES = 32_000_000
_MAX_RELEASE_LISTING_BYTES = 256_000_000
# A listing longer than this is not read to its end. See _passed_the_window.
_LONG_RELEASE_LISTING_PAGES = 10
_RELEASE_ORDER_MARGIN = timedelta(days=90)
_PRODUCTION_RELEASES_TOKEN_ENV = "DIGEST_GITHUB_RELEASES_TOKEN"
_RELEASES_TOKEN_ENV = "SHADOW_GITHUB_RELEASES_TOKEN"
_OPENAI_CANONICAL = "https://developers.openai.com/api/docs/changelog"


def _releases_token() -> str:
    """Prefer the production name. The shadow workflows still use the old one."""
    return os.environ.get(_PRODUCTION_RELEASES_TOKEN_ENV) or os.environ.get(
        _RELEASES_TOKEN_ENV, ""
    )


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


def _release_page_url(repo: str, page: int) -> str:
    """Build a releases URL only for a configured repository and page."""
    if repo not in GITHUB_REPOS or type(page) is not int or page < 1:
        raise ValueError("Invalid release page request")
    return (
        f"{GITHUB_API_BASE}/{repo}/releases?per_page={_RELEASES_PER_PAGE}&page={page}"
    )


def _validate_release_url(url: str, repo: str, expected_page: int) -> None:
    """Validate a GitHub continuation; callers derive their own request URL.

    GitHub emits numeric `/repositories/{id}/releases` links even when the
    request used `/repos/{owner}/{repo}/releases`. We accept that documented
    shape only as pagination metadata and never fetch the supplied URL.
    """
    try:
        parsed = urlsplit(url)
        query = parse_qs(parsed.query, strict_parsing=True)
        page_values = query.get("page", [])
        size_values = query.get("per_page", [])
        page = int(page_values[0]) if len(page_values) == 1 else 0
        valid = (
            parsed.scheme == "https"
            and parsed.netloc == "api.github.com"
            and (
                parsed.path == f"/repos/{repo}/releases"
                or re.fullmatch(r"/repositories/[0-9]+/releases", parsed.path)
                is not None
            )
            and parsed.username is None
            and parsed.password is None
            and parsed.fragment == ""
            and set(query) == {"page", "per_page"}
            and size_values == [str(_RELEASES_PER_PAGE)]
            and page_values == [str(page)]
            and page == expected_page
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Invalid GitHub release pagination URL")


def _newest_creation(batch: list[dict]) -> datetime | None:
    """Return a page's newest creation time, or None if any row lacks one."""
    if not batch or any(not isinstance(row.get("created_at"), str) for row in batch):
        return None
    return max(_published(row["created_at"]) for row in batch)


def _passed_the_window(pages: list[datetime | None], start: datetime) -> bool:
    """Say whether a long listing has gone far enough back to stop reading.

    A repository that releases several times a day has thousands of releases,
    too much to read on every run. GitHub lists the newest creation first, but
    does not promise it, so this checks it from page to page. A release can be
    published after it was created. The margin allows for that: only one created
    more than 90 days before the window and published inside it would be missed.
    """
    known = [page for page in pages if page is not None]
    return (
        len(known) == len(pages) >= _LONG_RELEASE_LISTING_PAGES
        and known == sorted(known, reverse=True)
        and known[-1] < start - _RELEASE_ORDER_MARGIN
    )


def _github_release_rows(repo: str, start: datetime) -> list[dict]:
    """Read every release in the window from the bounded public listing.

    GitHub does not guarantee `published_at` ordering. Every page is read
    until the API says there is no next page, or until a long listing is proven
    to be far past the window. Hitting a safety bound or an ambiguous pagination
    response is an incomplete source, never a success.
    """
    if start.utcoffset() is None:
        raise ValueError("Missing lookback timezone")
    token = _releases_token()
    if not token:
        raise ValueError("GitHub release listing incomplete: workflow token missing")
    if token and ("\r" in token or "\n" in token):
        raise ValueError("Invalid GitHub API credential")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Applied-AI-Dev-Digest-shadow",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    rows: list[dict] = []
    pages: list[datetime | None] = []
    total_bytes = 0
    for page in range(1, _MAX_RELEASE_PAGES + 1):
        url = _release_page_url(repo, page)
        _validate_release_url(url, repo, page)
        response = requests.get(
            url,
            timeout=15,
            headers=headers,
            stream=True,
            allow_redirects=False,
        )
        try:
            if response.status_code != 200 or response.is_redirect:
                raise ValueError("GitHub release listing unavailable")
            payload = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                if not isinstance(chunk, bytes):
                    raise ValueError("Invalid GitHub release response")
                payload.extend(chunk)
                total_bytes += len(chunk)
                if (
                    len(payload) > _MAX_RELEASE_PAGE_BYTES
                    or total_bytes > _MAX_RELEASE_LISTING_BYTES
                ):
                    raise ValueError("GitHub release listing exceeds byte limit")
            batch = json.loads(payload.decode("utf-8"))
            if not isinstance(batch, list) or not all(
                isinstance(row, dict) for row in batch
            ):
                raise ValueError("Invalid GitHub release listing")
            for row in batch:
                # Validate fields needed to establish temporal coverage for
                # every record, then retain only the requested lookback. This
                # keeps memory bounded by relevant releases, not all history.
                published = _published(row.get("published_at"))
                if (
                    type(row.get("draft")) is not bool
                    or type(row.get("prerelease")) is not bool
                ):
                    raise ValueError("Missing release status")
                if published >= start:
                    rows.append(row)
            pages.append(_newest_creation(batch))
            links = getattr(response, "links", {})
            if not isinstance(links, dict):
                raise ValueError("Invalid GitHub release pagination")
            next_link = links.get("next")
            if next_link is None:
                # An exact multiple of the page size can end on a full page.
                # Probe the next derived page; never infer chronology or stop
                # early from the release timestamps.
                if len(batch) == _RELEASES_PER_PAGE:
                    continue
                return rows
            if not isinstance(next_link, dict) or not isinstance(
                next_link.get("url"), str
            ):
                raise ValueError("Invalid GitHub release pagination")
            _validate_release_url(next_link["url"], repo, page + 1)
            if _passed_the_window(pages, start):
                return rows
        finally:
            response.close()
    raise ValueError("GitHub release listing exceeds page limit")


def _published(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("Missing publication date")
    stamp = datetime.fromisoformat(raw)
    if stamp.utcoffset() is None:
        raise ValueError("Missing publication timezone")
    return stamp.astimezone(UTC)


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
    first = start.astimezone(UTC).date()
    items: list[SourceItem] = []
    for offset in range(4):  # inclusive 72-hour collection window
        day = first + timedelta(days=offset)
        rows = _rows(f"{HF_DAILY_PAPERS_URL}?limit={_PAPERS_PER_DAY}&date={day}")
        if len(rows) >= _PAPERS_PER_DAY:
            raise ValueError("Paper listing reaches replay limit")
        for row in rows:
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
    rows = _github_release_rows(repo, start)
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


def _anthropic_posts(
    url: str, source: str, prefix: str, start: datetime, cursor: str | None
) -> SourcePage:
    """Read one Anthropic listing, or fail when it was not read completely."""
    posts, complete = parse_listing(
        _read(url, "text/html"),
        source,
        prefix,
        _MAX_ITEMS + 1,
        since=start.astimezone(UTC).date().isoformat(),
    )
    if not complete:
        raise ValueError("Incomplete Anthropic listing")
    items: list[SourceItem] = []
    for post in posts:
        stamp = datetime.fromisoformat(post["published"])
        if stamp.tzinfo is None:
            # A bare date is read as UTC midnight, like the changelogs.
            stamp = stamp.replace(tzinfo=UTC)
        items.append(SourceItem(post["url"], stamp))
    return _page(start, cursor, items)


def morning_adapters() -> dict[str, SourceAdapter]:
    """The morning roster: the expanded registry plus three approved sources."""
    from src.fetchers.hackernews_adapter import read_linked_pages

    sources = expanded_adapters()
    for url, (source, prefix) in ANTHROPIC_LISTINGS.items():
        sources[source] = partial(_anthropic_posts, url, source, prefix)
    sources["Hacker News"] = read_linked_pages
    return sources
