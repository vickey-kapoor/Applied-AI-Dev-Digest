"""Discover primary pages through Hacker News. Its own content is never evidence.

One Hacker News Search request covers the whole lookback. A title and score
only decide which links are opened. Date, address and text come from the page.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

from src.article_fetcher import (
    MAX_DOWNLOAD_BYTES,
    MIN_USEFUL_CHARS,
    _get,
    extract_text,
)
from src.constants import HN_MIN_SCORE
from src.fetchers.expanded_registry import _page, _read
from src.fetchers.hackernews_fetcher import _matches_keywords
from src.logger import get_logger
from src.source_collection import Skipped, SourceItem, SourcePage
from src.topic_config import get_active_keywords
from src.url_guard import UnsafeUrlError, check_url_shape

logger = get_logger(__name__)

SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"
_MAX_STORIES = 1000  # The API returns no more for one query.
_MAX_LINKS = 60
_WORKERS = 6

# Conversations about something published elsewhere.
_DISCUSSION_HOSTS = {
    "bsky.app",
    "linkedin.com",
    "news.ycombinator.com",
    "reddit.com",
    "threads.net",
    "twitter.com",
    "x.com",
    "youtu.be",
    "youtube.com",
}
_PAPER = re.compile(
    r"https?://(?:www\.)?(?:arxiv\.org/(?:abs|pdf|html)|huggingface\.co/papers)/"
    r"([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?)"
)
# Publishers declare press reports with this schema.org type.
_NEWS_REPORT = re.compile(r'"@type"\s*:\s*(?:\[[^\]]*)?"\w*NewsArticle"')
_META = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_DATE = re.compile(
    r"""(?:property|name|itemprop)\s*=\s*["']?(?:article:published_time|"""
    r"""datePublished|citation_(?:online_|publication_)?date)\b""",
    re.IGNORECASE,
)
_CONTENT = re.compile(r"""\bcontent\s*=\s*["']([^"']+)""", re.IGNORECASE)
_JSON_DATE = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')
_TIME = re.compile(r"""<time\b[^>]*\bdatetime\s*=\s*["']([^"']+)""", re.IGNORECASE)
# A full date in the address, as in /2026/12/10/ or /2026/Dec/21/.
_PATH_DATE = re.compile(r"/(20\d\d)/(\d\d?|[A-Za-z]{3})/(\d\d?)/")


class _Unusable(ValueError):
    """The link was judged and cannot serve as primary evidence."""


def _stories(start: datetime) -> list[dict]:
    """Every story over the score floor since start, or raise."""
    query = urlencode(
        {
            "tags": "story",
            "numericFilters": f"created_at_i>={int(start.timestamp())},"
            f"points>={HN_MIN_SCORE}",
            "attributesToRetrieve": "title,url,created_at_i",
            "attributesToHighlight": "",
            "hitsPerPage": _MAX_STORIES,
        }
    )
    result = json.loads(_read(f"{SEARCH_URL}?{query}", "application/json"))
    hits = result.get("hits") if isinstance(result, dict) else None
    if (
        not isinstance(hits, list)
        or not all(
            isinstance(hit, dict)
            and isinstance(hit.get("title"), str)
            and type(hit.get("created_at_i")) is int
            and isinstance(hit.get("url"), (str, type(None)))
            for hit in hits
        )
        or result.get("nbHits") != len(hits)
        or not 0 < len(hits) < _MAX_STORIES
        # Dozens of stories a day pass the floor. None in the last day of the
        # window means the search index has stalled.
        or max(hit["created_at_i"] for hit in hits)
        < (start + timedelta(hours=48)).timestamp()
    ):
        raise ValueError("Incomplete Hacker News window")
    return hits


def _publication(markup: str, url: str) -> datetime:
    """The date the page states, in its markup or else in its own address.

    Dates that conflict within one kind of markup are ignored.
    """
    metadata = [
        match[1]
        for tag in _META.findall(markup)
        if _META_DATE.search(tag) and (match := _CONTENT.search(tag))
    ]
    embedded = markup.replace('\\"', '"')
    for found in (metadata, _JSON_DATE.findall(embedded), _TIME.findall(markup)):
        stamps = []
        for raw in found:
            try:
                stamp = datetime.fromisoformat(raw.strip().replace("/", "-"))
            except ValueError:
                continue
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            stamps.append(stamp.astimezone(UTC))
        if stamps and max(stamps) - min(stamps) <= timedelta(days=1):
            return stamps[0]
    if match := _PATH_DATE.search(urlsplit(url).path):
        month = "%m" if match[2].isdigit() else "%b"
        try:
            stamp = datetime.strptime("/".join(match.groups()), f"%Y/{month}/%d")
            return stamp.replace(tzinfo=UTC)
        except ValueError:
            pass
    raise _Unusable("no clear publication date")


def _is_discussion(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == name or host.endswith(f".{name}") for name in _DISCUSSION_HOSTS)


def _primary_page(url: str) -> SourceItem:
    """Open a link with the guarded reader and describe the page it reaches."""
    if paper := _PAPER.match(url):
        url = f"https://arxiv.org/abs/{paper[1]}"
    body = bytearray()
    with _get(url) as response:
        if response.status_code != 200:
            raise OSError(f"HTTP {response.status_code}")
        if "html" not in response.headers.get("Content-Type", "").lower():
            raise _Unusable("not an HTML page")
        for chunk in response.iter_content(chunk_size=65536):
            body.extend(chunk)
            if len(body) >= MAX_DOWNLOAD_BYTES:
                break
        final_url = response.url
        markup = body.decode(response.encoding or "utf-8", errors="replace")
    if _is_discussion(final_url):
        raise _Unusable("discussion page")
    if len(extract_text(markup)) < MIN_USEFUL_CHARS:
        raise _Unusable("too little readable text")
    if _NEWS_REPORT.search(markup.replace('\\"', '"')):
        raise _Unusable("news report, not a primary source")
    return SourceItem(
        final_url, _publication(markup, final_url), discovered_via="Hacker News"
    )


def _attempt(url: str) -> SourceItem | tuple[str, bool | None]:
    """The page, or why it was skipped and whether its server answered.

    None means that the link was refused without asking any server.
    """
    try:
        check_url_shape(url)
    except UnsafeUrlError:
        return "unsafe address", None
    if _is_discussion(url):
        return "discussion page", None
    try:
        return _primary_page(url)
    except _Unusable as exc:
        return str(exc), True
    except (OSError, LookupError, UnsafeUrlError) as exc:
        # The guard reports a failed lookup as unsafe, so it counts here too.
        if str(exc).startswith("HTTP "):
            return f"unreadable: {exc}", True
        return f"unreadable: {type(exc).__name__}", False


def discover(start: datetime) -> tuple[list[SourceItem], list[Skipped]]:
    """Find primary pages published in the window and explain every other story."""
    keywords = get_active_keywords()
    stories = [
        hit for hit in _stories(start) if _matches_keywords(hit["title"], keywords)
    ]
    links = {hit["url"]: hit["created_at_i"] for hit in stories if hit.get("url")}
    skipped = [Skipped("", "self-post") for hit in stories if not hit.get("url")]
    if len(links) > _MAX_LINKS:
        raise ValueError("Too many Hacker News links to open")

    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        outcomes = dict(zip(links, pool.map(_attempt, links), strict=True))

    items: dict[str, SourceItem] = {}
    silent = reached = 0
    for url, outcome in outcomes.items():
        if isinstance(outcome, tuple):
            reason, answered = outcome
            silent += answered is False
            reached += answered is True
            skipped.append(Skipped(url, reason))
            continue
        reached += 1
        if outcome.published_at < start:
            skipped.append(Skipped(url, "published before the window"))
        elif outcome.published_at.timestamp() > links[url] + 24 * 60 * 60:
            skipped.append(Skipped(url, "dated after it was shared"))
        elif outcome.url in items:
            skipped.append(Skipped(url, "same page as another story"))
        else:
            items[outcome.url] = outcome
    if silent > 1 and not reached:
        # No server answered at all. That is an outage, not a quiet window.
        raise ValueError("No Hacker News link could be opened")
    return list(items.values()), skipped


def read_linked_pages(start: datetime, cursor: str | None) -> SourcePage:
    """Source adapter. Skipped stories are recorded and never fail the source."""
    if start.utcoffset() is None:
        raise ValueError("Missing lookback timezone")
    items, skipped = discover(start)
    for story in skipped:
        logger.info("Hacker News story skipped (%s): %s", story.reason, story.url)
    logger.info("Hacker News: %d pages found, %d skipped", len(items), len(skipped))
    return replace(_page(start, cursor, items), skipped=tuple(skipped))
