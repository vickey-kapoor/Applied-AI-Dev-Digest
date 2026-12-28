"""Fetch Anthropic's own posts from anthropic.com.

Anthropic has no feed. /rss.xml, /feed.xml, /index.xml, /news/rss.xml,
/news/feed.xml and /engineering/rss.xml all answer 404, which is why one
Anthropic item reached this digest in its whole history while Hacker News
supplied 179. The listing pages are the source instead: robots.txt says
`Allow: /`, both /news and /engineering answer 200 to a plain client, and so
do the post pages — the summarizer reads 7,000 to 12,000 characters from
them, where OpenAI's blog gives a 150-character meta description through
Cloudflare.

What is parsed is the content payload the listing page already carries, not
its markup. Each listing streams its posts as JSON objects holding `title`,
`summary`, `publishedOn` and `slug`, and those field names are the site's
content model rather than its presentation: the visible markup names classes
like `PublicationList-module-scss-module__KxYrHG__date`, whose hash changes
on every rebuild, and the visible list is also the short one — 10 posts
against the payload's 276, with a day-resolution date against the payload's
timestamp.

The scan is deliberately not anchored to how Next.js streams that payload.
Any JSON object in the document carrying both `publishedOn` and `slug` is
read as a post, so moving the payload between `self.__next_f`, an inline
`__NEXT_DATA__` or whatever comes next costs nothing. A shape change that
defeats it yields zero posts and a warning, never an exception: a redesign
should cost Anthropic coverage for a day, not the digest.

The posts are spread over several chunks in no useful order, so all of them
are read. Stopping at the first chunk with posts hid the newest ones from
21-Oct-2026: that chunk usually holds only "related article" cards.
"""

import json
import re

import requests

from src.constants import (
    ANTHROPIC_LISTINGS,
    ANTHROPIC_MAX_ITEMS,
    REQUEST_TIMEOUT,
    USER_AGENT,
)
from src.fetchers._health import record_source_health
from src.logger import get_logger
from src.utils.retry import retry_with_backoff

logger = get_logger(__name__)

# The marker that says "a post object starts somewhere behind this".
_POST_FIELD = '"publishedOn"'

# A post object must carry a slug too; `publishedOn` alone also appears on
# the site's other content types.
_SLUG_FIELD = '"slug"'

# Post dates as they appear anywhere in the raw page, escaped or not. Compared
# with the posts actually read, this shows when a newer one was missed.
_ANY_DATE = re.compile(r'publishedOn\\*"\s*:\s*\\*"(\d{4}-\d{2}-\d{2})')

# Content types that are posts. Objects without a type are read as posts too.
_POST_TYPES = {"article", "post"}

# Article types that are also the path a post lives under.
_ARTICLE_PATHS = {"news": "/news/", "research": "/research/"}

# Each chunk of the streamed payload is a JSON string literal, so the document
# holds the content escaped once over. Decoding the literals turns \" back into
# " and ’ into the apostrophe, which is what the scan below reads.
_PUSHED_CHUNK = re.compile(r"\.push\(\[\d+\s*,\s*(\"(?:[^\"\\]|\\.)*\")", re.DOTALL)


@retry_with_backoff(exceptions=(requests.RequestException,))
def _get(url: str) -> str:
    """Fetch a listing page."""
    response = requests.get(
        url,
        timeout=REQUEST_TIMEOUT,
        headers={"User-Agent": USER_AGENT},
    )
    response.raise_for_status()
    return response.text


def _decoded_payloads(document: str) -> list[str]:
    """The document, plus every JSON string literal streamed inside it.

    The document itself comes first so a payload embedded unescaped — an
    inline `__NEXT_DATA__` script, say — is found without any unescaping at
    all. A literal that will not decode is skipped rather than raising.
    """
    texts = [document]
    for match in _PUSHED_CHUNK.finditer(document):
        try:
            texts.append(json.loads(match.group(1)))
        except (json.JSONDecodeError, ValueError):
            continue
    return texts


def _object_start(text: str, from_index: int) -> int | None:
    """Index of the `{` opening the object that contains from_index.

    Walks back counting braces, so a nested object's own `{` does not end the
    search. Quoted braces inside string values would mislead it; none of the
    content fields carry one, and a misread object simply fails to decode.
    """
    depth = 0
    index = from_index
    while index >= 0:
        char = text[index]
        if char == "}":
            depth += 1
        elif char == "{":
            if depth == 0:
                return index
            depth -= 1
        index -= 1
    return None


def _dated_in(text: str) -> list[dict]:
    """Every JSON object in text that carries a publication date."""
    decoder = json.JSONDecoder()
    dated, seen_starts = [], set()

    for match in re.finditer(re.escape(_POST_FIELD), text):
        start = _object_start(text, match.start())
        if start is None or start in seen_starts:
            continue
        seen_starts.add(start)
        try:
            obj, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("publishedOn"):
            dated.append(obj)

    return dated


def _posts_in(text: str) -> list[dict]:
    """Every JSON object in text that reads as a post."""
    return [obj for obj in _dated_in(text) if obj.get("slug")]


def _slug_of(post: dict) -> str:
    """The post's URL slug, from either shape the payload uses."""
    slug = post.get("slug")
    if isinstance(slug, dict):
        slug = slug.get("current")
    return (slug or "").strip().strip("/") if isinstance(slug, str) else ""


def _path_of(post: dict, slug: str, prefix: str) -> str | None:
    """The post's own path, or None when its type has no known path.

    The listing a post was found on does not decide this: /engineering lists
    posts that live under /research/, and launches have a page of their own.
    """
    linked = post.get("linkedUrl")
    if isinstance(linked, str) and re.match(r"/[^/]", linked):
        return linked
    kind = post.get("articleType")
    base = _ARTICLE_PATHS.get(kind) if kind else prefix
    return f"{base}{slug}" if base else None


def _item_from(post: dict, source: str, prefix: str) -> dict | None:
    """Turn one payload post into a digest item, or None if it is unusable."""
    slug = _slug_of(post)
    title = (post.get("title") or "").strip()
    published = (post.get("publishedOn") or "").strip()
    if not slug or not title or not published:
        return None
    path = _path_of(post, slug, prefix)
    if path is None or post.get("_type", "post") not in _POST_TYPES:
        return None

    return {
        "title": title,
        # The listing's own summary, written by Anthropic. The summarizer reads
        # the full post anyway; this is what the ranker screens on.
        "summary": (post.get("summary") or "").strip(),
        "url": f"https://www.anthropic.com{path}",
        "source": source,
        # Dates arrive two ways, as a timestamp with a trailing Z or as a bare
        # date. fetcher._parse_published reads both, treating the bare date as
        # UTC midnight.
        "published": published,
        "type": "announcement",
    }


def _merged(posts: list[dict]) -> list[dict]:
    """One post per slug: the most complete copy, with gaps filled from others."""
    copies: dict[str, list[dict]] = {}
    for post in posts:
        copies.setdefault(_slug_of(post), []).append(post)

    merged = []
    for same in copies.values():
        full: dict = {}
        for post in sorted(same, key=lambda p: sum(map(bool, p.values()))):
            full.update({k: v for k, v in post.items() if v or k not in full})
        merged.append(full)
    return merged


def _fetch_listing(
    url: str, source: str, prefix: str, max_items: int
) -> tuple[list[dict], bool]:
    """Fetch and parse one listing page."""
    return parse_listing(_get(url), source, prefix, max_items)


def parse_listing(
    document: str, source: str, prefix: str, max_items: int, since: str = ""
) -> tuple[list[dict], bool]:
    """Read the posts on one listing page.

    Returns its newest items and whether the listing was read completely. It
    was not when it held no posts, or when the page shows a date newer than
    every returned item that belongs to nothing we could read. Age alone is
    never a reason: Anthropic may simply not have posted. With `since`, a day
    as YYYY-MM-DD, an unread date from that day on also makes it incomplete.
    """
    dated = [obj for text in _decoded_payloads(document) for obj in _dated_in(text)]
    posts = [obj for obj in dated if obj.get("slug")]
    if not posts:
        logger.warning("No posts found in the %s listing — the page shape may have changed", source)
        return [], False

    merged = _merged(posts)
    # Only the page's own cards have a summary field. The compact ones link to
    # related posts from anywhere on the site and would crowd out the listing.
    listed = [post for post in merged if "summary" in post] or merged
    # Dates often have no time, so same-day posts tie and the central cap keeps
    # the first ones. Launches have a page of their own; put those first.
    listed.sort(key=lambda post: not post.get("linkedUrl"))
    items = [item for post in listed if (item := _item_from(post, source, prefix))]

    newest = sorted(items, key=lambda i: i["published"], reverse=True)
    logger.info(
        "Parsed %d %s posts, keeping the newest %d (%d related, %d unusable)",
        len(newest), source, max_items, len(merged) - len(listed), len(listed) - len(items),
    )

    read = {str(obj["publishedOn"])[:10] for obj in dated}
    latest = newest[0]["published"][:10] if newest else ""
    missed = {day for day in _ANY_DATE.findall(document) if day > latest or since and day >= since} - read
    if missed:
        logger.warning("The %s listing has unread posts up to %s", source, max(missed))
    return newest[:max_items], bool(newest) and not missed


def fetch_anthropic_posts(max_items: int = ANTHROPIC_MAX_ITEMS) -> list[dict]:
    """Fetch the newest posts from Anthropic's news and engineering listings.

    Args:
        max_items: Most items to keep per listing

    Returns:
        Items from both listings. A listing that cannot be read contributes
        nothing and leaves the other one's items in place — losing the
        engineering post should not cost the news post too.
    """
    items: list[dict] = []
    attempted = 0
    succeeded = 0
    failed = 0
    error = ""

    for url, (source, prefix) in ANTHROPIC_LISTINGS.items():
        attempted += 1
        try:
            found, complete = _fetch_listing(url, source, prefix, max_items)
            items.extend(found)
            if complete:
                succeeded += 1
            else:
                failed += 1
                error = "anthropic_listing_incomplete"
        except Exception:
            failed += 1
            logger.error("Failed to fetch the %s listing from %s", source, url)

    record_source_health(
        "Anthropic",
        attempted=attempted,
        succeeded=succeeded,
        failed=failed,
        error=error or ("all_anthropic_listings_failed" if attempted and succeeded == 0 else ""),
    )

    return items
