"""Fetch developer product updates from major AI lab blogs."""

from datetime import datetime, timezone
import html
from html.parser import HTMLParser
import socket

import feedparser
import requests

from src.constants import BLOG_FEEDS, FILTER_KEYWORDS, REQUEST_TIMEOUT, USER_AGENT
from src.logger import get_logger
from src.relevance_filter import has_groundable_content, is_excluded, matches_any_keyword, normalize_published_utc
from src.utils.retry import retry_with_backoff

logger = get_logger(__name__)


class _HTMLTextExtractor(HTMLParser):
    """Extract plain text from HTML content, ignoring scripts, styles, and image captions."""

    _SKIP_TAGS = {"script", "style", "figcaption", "noscript"}

    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs):
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str):
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str):
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return " ".join("".join(self._parts).split())


def _is_dev_relevant(post: dict, filter_keywords: list[str] | None = None) -> bool:
    """Check if a post is developer-relevant using word-boundary keywords and exclusions."""
    excluded, _ = is_excluded(post)
    if excluded:
        return False
    text = f"{post.get('title', '')} {post.get('summary', '')}"
    keywords = filter_keywords if filter_keywords is not None else FILTER_KEYWORDS
    return bool(matches_any_keyword(text, keywords))


def _strip_html(text: str) -> str:
    """Remove HTML tags and decode entities from text."""
    extractor = _HTMLTextExtractor()
    extractor.feed(text)
    return html.unescape(extractor.get_text())


@retry_with_backoff(
    max_retries=2,
    base_delay=1.0,
    exceptions=(requests.Timeout, requests.ConnectionError, socket.timeout, OSError),
)
def _fetch_feed_bytes(url: str) -> bytes:
    """Fetch raw RSS/Atom feed bytes with an explicit per-request bounded timeout."""
    resp = requests.get(
        url,
        timeout=REQUEST_TIMEOUT,
        headers={"User-Agent": USER_AGENT},
    )
    resp.raise_for_status()
    return resp.content


def _parse_blog_feed(url: str):
    """Fetch with bounded per-request timeout and parse RSS/Atom feed (thread-safe)."""
    raw_bytes = _fetch_feed_bytes(url)
    return feedparser.parse(raw_bytes)


def _parse_date(entry: dict) -> str:
    """Parse publication date from feed entry and normalize to UTC ISO-8601."""
    for field in ["published", "updated", "created"]:
        date_str = entry.get(field, "")
        if date_str:
            try:
                parsed = entry.get(f"{field}_parsed")
                if parsed:
                    dt = datetime(*parsed[:6], tzinfo=timezone.utc)
                    return dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
            except (TypeError, ValueError):
                pass
            normalized = normalize_published_utc(date_str)
            if normalized:
                return normalized
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _extract_entry_summary(entry: dict) -> str:
    """Extract clean text summary from RSS summary, description, or Atom content."""
    raw = entry.get("summary", "") or entry.get("description", "")
    if not raw:
        content_list = entry.get("content")
        if isinstance(content_list, list) and content_list:
            first = content_list[0]
            if isinstance(first, dict):
                raw = first.get("value", "") or ""
    cleaned = _strip_html(raw)
    if len(cleaned) > 1200:
        cleaned = cleaned[:1197] + "..."
    return cleaned.strip()


def _fetch_single_feed(source: str, url: str, max_per_source: int, filter_keywords: list[str] | None = None) -> list[dict]:
    """Fetch and filter posts from a single RSS/Atom feed (fails closed when none match)."""
    try:
        feed = _parse_blog_feed(url)

        if feed.bozo and not feed.entries:
            logger.warning("%s feed parse error", source)
            return []

        posts = []
        # Inspect up to max(max_per_source * 3, 10) recent entries before enforcing per-source cap
        scan_limit = max(max_per_source * 3, 10)
        for entry in feed.entries[:scan_limit]:
            title = (entry.get("title", "") or "").strip()
            summary = _extract_entry_summary(entry)
            link = (entry.get("link", "") or "").strip()
            published = _parse_date(entry)

            post = {
                "title": title,
                "summary": summary,
                "raw_summary": summary,
                "url": link,
                "source": source,
                "published": published,
                "type": "announcement",
            }
            if _is_dev_relevant(post, filter_keywords):
                posts.append(post)
                if len(posts) >= max_per_source:
                    break

        return posts

    except (requests.Timeout, socket.timeout):
        logger.error("%s blog request timed out", source)
        return []
    except Exception:
        logger.error("Failed to fetch %s blog", source)
        return []


def fetch_blog_posts(max_results: int = 5, filter_keywords: list[str] | None = None) -> list[dict]:
    """
    Fetch recent developer product updates from Tier 1 AI lab blogs.

    Args:
        max_results: Maximum total number of posts to return
        filter_keywords: Optional keyword list for relevance filtering (defaults to FILTER_KEYWORDS)

    Returns:
        List of normalized post dictionaries
    """
    all_posts = []
    max_per_source = max(1, max_results // len(BLOG_FEEDS) + 1)

    for source, url in BLOG_FEEDS.items():
        posts = _fetch_single_feed(source, url, max_per_source, filter_keywords)
        all_posts.extend(posts)

    # Prioritize groundable blog posts before truncating to max_results so empty RSS
    # summaries cannot displace eligible technical posts prior to ranking.
    groundable = [p for p in all_posts if has_groundable_content(p)[0]]
    ungroundable = [p for p in all_posts if not has_groundable_content(p)[0]]
    groundable.sort(key=lambda x: x.get("published", ""), reverse=True)
    ungroundable.sort(key=lambda x: x.get("published", ""), reverse=True)

    return (groundable + ungroundable)[:max_results]
