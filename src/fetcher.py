"""Aggregate items from all fetcher sources (blogs, GitHub, Hacker News, HF Papers)."""

from concurrent.futures import ThreadPoolExecutor, as_completed

from src.constants import DEDUP_SIMILARITY_THRESHOLD, THREAD_POOL_WORKERS
from src.fetchers.blog_fetcher import fetch_blog_posts
from src.fetchers.github_fetcher import fetch_github_releases
from src.fetchers.hackernews_fetcher import fetch_hackernews_stories
from src.fetchers.huggingface_fetcher import fetch_huggingface_papers
from src.logger import get_logger
from src.relevance_filter import (
    canonicalize_url,
    deduplicate_items,
    has_groundable_content,
    is_excluded,
    is_relevant_item,
    normalize_published_utc,
)
from src.topic_config import get_active_topics

logger = get_logger(__name__)


def _deduplicate_by_url(items: list[dict]) -> list[dict]:
    """Remove duplicate items based on canonicalized URL."""
    return deduplicate_items(items, cluster_events=False)


def _attach_provenance(item: dict) -> dict:
    """Ensure raw_summary, canonical_url, normalized UTC published, and provenance are preserved."""
    enriched = item.copy()
    raw = enriched.get("raw_summary")
    if raw is None:
        raw = enriched.get("summary", "") or ""
        enriched["raw_summary"] = raw
    url = enriched.get("url", "") or ""
    canon = enriched.get("canonical_url") or canonicalize_url(url)
    if canon:
        enriched["canonical_url"] = canon
    published = normalize_published_utc(enriched.get("published", ""))
    if published:
        enriched["published"] = published
    enriched["provenance"] = {
        "source": enriched.get("source", "Unknown"),
        "url": url,
        "canonical_url": canon,
        "published": published,
        "type": enriched.get("type", "announcement"),
        "content_chars": len(raw),
    }
    return enriched


def fetch_all(max_results: int = 20, filter_keywords: list[str] | None = None) -> list[dict]:
    """Fetch items from all sources in parallel, deduplicate, filter, and sort by UTC date.

    Args:
        max_results: Maximum number of items to return
        filter_keywords: Keyword list used to filter every source to matching topics only

    Returns:
        Combined, deduplicated, relevance-filtered, and UTC-sorted list of items
    """
    fetchers = [
        ("Blogs", lambda: fetch_blog_posts(max_results=10, filter_keywords=filter_keywords)),
        ("GitHub", fetch_github_releases),
        ("Hacker News", lambda: fetch_hackernews_stories(filter_keywords=filter_keywords)),
        ("HF Papers", lambda: fetch_huggingface_papers(filter_keywords=filter_keywords)),
    ]

    all_items: list[dict] = []

    with ThreadPoolExecutor(max_workers=max(THREAD_POOL_WORKERS, len(fetchers))) as executor:
        future_to_source = {
            executor.submit(fn): name
            for name, fn in fetchers
        }

        for future in as_completed(future_to_source):
            source = future_to_source[future]
            try:
                results = future.result()
                logger.info("Fetched %d items from %s", len(results), source)
                all_items.extend(_attach_provenance(item) for item in results)
            except Exception as exc:
                logger.error("Failed to fetch from %s: %s", source, exc)

    # Deduplicate by canonical URL + same-event clustering (preferring primary sources)
    unique = deduplicate_items(
        all_items,
        similarity_threshold=DEDUP_SIMILARITY_THRESHOLD,
        cluster_events=True,
    )
    logger.info("After canonical URL & event deduplication: %d unique items", len(unique))

    # Apply uniform exclusions and word-boundary keyword filtering across ALL sources
    topics = get_active_topics() if filter_keywords else None
    filtered = []
    for item in unique:
        if filter_keywords:
            relevant, topic_id, _ = is_relevant_item(item, filter_keywords=filter_keywords, topics=topics)
            if not relevant:
                continue
            if topic_id and not item.get("topic_id"):
                item = {**item, "topic_id": topic_id}
        else:
            excluded, _ = is_excluded(item)
            if excluded:
                continue
        filtered.append(item)

    if filter_keywords:
        logger.info("After relevance & exclusion filter: %d items match active topics", len(filtered))

    # Prioritize groundable items before truncating to max_results so recent
    # metadata-only HN stories or empty RSS entries cannot evict eligible updates.
    groundable_items = []
    ungroundable_items = []
    for item in filtered:
        ok, _ = has_groundable_content(item)
        if ok:
            groundable_items.append(item)
        else:
            ungroundable_items.append(item)

    groundable_items.sort(key=lambda x: normalize_published_utc(x.get("published", "")), reverse=True)
    ungroundable_items.sort(key=lambda x: normalize_published_utc(x.get("published", "")), reverse=True)

    prioritized = groundable_items + ungroundable_items
    return prioritized[:max_results]
