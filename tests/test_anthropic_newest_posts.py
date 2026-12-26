"""Anthropic listings spread posts over several streamed chunks.

Listing cards carry a summary. Compact "related article" cards from anywhere
on the site do not, and can arrive in an earlier chunk.
"""

import json
from unittest.mock import patch

import pytest

from src.fetchers import anthropic_fetcher as fetcher
from src.fetchers._health import reset_source_health, snapshot_source_health

NEWS = "https://www.anthropic.com/news"
ENGINEERING = "https://www.anthropic.com/engineering"


def card(slug, published, kind="news", **extra):
    """A listing card, in the site's fullest shape."""
    return {
        "_type": "article",
        "articleType": kind,
        "title": f"Title {slug}",
        "summary": f"Summary {slug}",
        "publishedOn": published,
        "slug": {"_type": "slug", "current": slug},
        "linkedUrl": None,
        **extra,
    }


def related(slug, published, kind="news", **extra):
    """A compact card linking to a post that the page itself does not list."""
    post = card(slug, published, kind, **extra)
    del post["summary"], post["linkedUrl"]
    return {**post, "slug": {"current": slug}, **extra}


def page(*chunks):
    return "".join(
        f"<script>self.__next_f.push([1,{json.dumps(json.dumps({'posts': posts}))}])</script>"
        for posts in chunks
    )


def fetch(news, engineering=None, **kwargs):
    healthy = page([card("steady", "2026-01-01", "research")])
    pages = {NEWS: news, ENGINEERING: engineering or healthy}
    reset_source_health()
    with patch.object(fetcher, "_get", side_effect=pages.__getitem__):
        items = fetcher.fetch_anthropic_posts(**kwargs)
    return items, snapshot_source_health()["Anthropic"]


def from_news(items):
    return [item for item in items if item["source"] == "Anthropic"]


def test_newest_post_in_a_later_chunk_is_returned():
    items, health = fetch(
        page([card("old", "2026-11-06")], [card("new", "2026-12-22")])
    )
    assert [item["title"] for item in from_news(items)] == ["Title new", "Title old"]
    assert health["failed"] == 0


def test_single_chunk_listing_is_unchanged():
    items, health = fetch(page([card("new", "2026-12-22"), card("old", "2026-11-06")]))
    assert [item["title"] for item in from_news(items)] == ["Title new", "Title old"]
    assert health["failed"] == 0


@pytest.mark.parametrize("full_first", [True, False])
def test_most_complete_copy_of_a_post_is_kept(full_first):
    chunks = [[card("same", "2026-12-22")], [related("same", "2026-12-22")]]
    items, _ = fetch(page(*(chunks if full_first else chunks[::-1])))
    assert [item["summary"] for item in from_news(items)] == ["Summary same"]


def test_related_cards_do_not_displace_listed_posts():
    items, _ = fetch(
        page(
            [related("elsewhere", "2026-12-22", "research")],
            [card("launch", "2026-12-21")],
        ),
        max_items=1,
    )
    assert [item["title"] for item in from_news(items)] == ["Title launch"]


def test_compact_posts_are_used_when_no_card_has_a_summary():
    items, _ = fetch(page([related("only", "2026-12-22")]))
    assert [item["title"] for item in from_news(items)] == ["Title only"]


def test_post_url_follows_the_page_data():
    engineering = page([card("rust", "2026-11-25", "research")])
    items, _ = fetch(
        page(
            [
                card("plain", "2026-12-22"),
                card("launch", "2026-12-21", linkedUrl="/launch-page"),
                card("offsite", "2026-12-20", linkedUrl="//example.com/x"),
            ]
        ),
        engineering,
    )
    assert [item["url"] for item in items] == [
        "https://www.anthropic.com/news/plain",
        "https://www.anthropic.com/launch-page",
        "https://www.anthropic.com/news/offsite",
        "https://www.anthropic.com/research/rust",
    ]


def test_launch_page_comes_first_among_posts_of_the_same_day():
    items, _ = fetch(
        page(
            [
                card("newer", "2026-12-22"),
                card("essay", "2026-12-21"),
                card("launch", "2026-12-21", linkedUrl="/launch"),
            ]
        )
    )
    titles = [item["title"] for item in from_news(items)]
    assert titles == ["Title newer", "Title launch", "Title essay"]


def test_other_content_types_are_excluded():
    items, health = fetch(
        page(
            [
                {**card("banner", "2026-12-23"), "_type": "banner"},
                card("webinar", "2026-12-23", "event"),
                card("post", "2026-12-22"),
            ]
        )
    )
    assert [item["title"] for item in from_news(items)] == ["Title post"]
    assert health["failed"] == 0


def test_unreadable_newer_post_is_reported_and_older_posts_are_kept():
    broken = '<script>x("{\\"publishedOn\\":\\"2026-12-22\\", oops")</script>'
    items, health = fetch(page([card("old", "2026-11-06")]) + broken)
    assert [item["title"] for item in from_news(items)] == ["Title old"]
    assert (health["succeeded"], health["failed"]) == (1, 1)
    assert health["error"] == "anthropic_listing_incomplete"


def test_unreadable_older_post_is_not_reported():
    broken = '<script>x("{\\"publishedOn\\":\\"2025-01-01\\", oops")</script>'
    _, health = fetch(page([card("new", "2026-11-06")]) + broken)
    assert health["failed"] == 0


def test_readable_card_without_a_slug_is_not_reported():
    linked = {**card("page", "2026-12-23", linkedUrl="/conjectures"), "slug": None}
    items, health = fetch(page([linked, card("post", "2026-12-22")]))
    assert [item["title"] for item in from_news(items)] == ["Title post"]
    assert health["failed"] == 0


def test_listed_card_with_an_empty_summary_is_kept():
    items, _ = fetch(
        page([card("bare", "2026-12-22", summary=None), card("post", "2026-12-21")])
    )
    assert [item["title"] for item in from_news(items)] == ["Title bare", "Title post"]


def test_quiet_listing_is_not_reported_as_stale():
    _, health = fetch(page([card("old", "2020-01-01")]))
    assert (health["succeeded"], health["failed"], health["error"]) == (2, 0, "")


def test_listing_without_posts_is_reported():
    items, health = fetch("<html><p>Redesigned</p></html>")
    assert from_news(items) == []
    assert (health["succeeded"], health["failed"]) == (1, 1)
