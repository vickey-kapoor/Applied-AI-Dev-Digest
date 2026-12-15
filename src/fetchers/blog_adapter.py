"""Expose the curated blog registry to overlapping source collection."""

from datetime import datetime, timezone
from functools import partial
from urllib.parse import urljoin

import feedparser

from src.article_fetcher import _get
from src.collection_runner import SourceAdapter
from src.constants import BLOG_FEEDS
from src.source_collection import SourceItem, SourcePage

_MAX_FEED_BYTES = 2_000_000
_MAX_ARTICLES_PER_FEED = 100
_FEED_ACCEPT = "application/rss+xml,application/atom+xml,application/xml,text/xml"


def _fetch_feed(feed_url: str) -> tuple[bytes, str]:
    body = bytearray()
    with _get(feed_url, accept=_FEED_ACCEPT) as response:
        if response.status_code != 200:
            raise ValueError("Blog feed did not return HTTP 200")
        for chunk in response.iter_content(chunk_size=65536):
            body.extend(chunk)
            if len(body) > _MAX_FEED_BYTES:
                raise ValueError("Blog feed exceeds size limit")
        return bytes(body), response.url


def _read_blog(feed_url: str, window_start: datetime, cursor: str | None) -> SourcePage:
    """Replay primary links in the requested window, including the boundary."""
    if window_start.utcoffset() is None:
        raise ValueError("Blog lookback requires a timezone")
    payload, final_url = _fetch_feed(feed_url)
    feed = feedparser.parse(payload)
    if feed.bozo or not feed.version:
        raise ValueError("Blog feed is malformed or incomplete")

    items = []
    for entry in feed.entries:
        parsed_date = entry.get("published_parsed") or entry.get("created_parsed")
        if not parsed_date:
            raise ValueError("Blog entry lacks a confirmed publication date")
        year, month, day, hour, minute, second = parsed_date[:6]
        published_at = datetime(
            year, month, day, hour, minute, second, tzinfo=timezone.utc
        )
        if published_at < window_start:
            continue
        if not entry.get("link"):
            raise ValueError("Recent blog entry lacks a primary URL")
        items.append(SourceItem(urljoin(final_url, entry["link"]), published_at))
        if len(items) > _MAX_ARTICLES_PER_FEED:
            raise ValueError("Blog feed exceeds article limit")

    # These feeds expose a complete page, so this adapter always re-reads it.
    return SourcePage(tuple(items), cursor)


def curated_blog_adapters() -> dict[str, SourceAdapter]:
    """Build one adapter per primary-source blog listed in the existing registry."""
    return {source: partial(_read_blog, url) for source, url in BLOG_FEEDS.items()}
