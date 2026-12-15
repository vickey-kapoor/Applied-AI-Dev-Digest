import importlib.util
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest


WINDOW = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)


def blog():
    assert importlib.util.find_spec("src.fetchers.blog_adapter"), (
        "Blog adapter is missing"
    )
    from src.fetchers import blog_adapter

    return blog_adapter


def rss(*items):
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        "<title>Engineering</title><link>https://example.org</link>"
        "<description>Technical notes</description>"
        + "".join(items)
        + "</channel></rss>"
    ).encode()


def post(path, date):
    return f"<item><title>Post</title>{path}{date}</item>"


def test_curated_blog_replays_window_without_inventing_date_or_using_cursor_as_cutoff():
    module = blog()
    adapters = module.curated_blog_adapters()
    assert adapters.keys() == module.BLOG_FEEDS.keys()
    source = "Google Research"
    feed = rss(
        post("<link>/old</link>", "<pubDate>Fri, 11 Dec 2026 22:00:00 -0600</pubDate>"),
        post(
            "<link>/at-cutoff</link>",
            "<pubDate>Sat, 12 Dec 2026 00:00:00 -0600</pubDate>",
        ),
        post("<link>/new</link>", "<pubDate>Sun, 13 Dec 2026 00:00:00 -0600</pubDate>"),
    )
    with patch.object(
        module, "_fetch_feed", return_value=(feed, "https://example.org/feed")
    ) as fetch:
        page = adapters[source](WINDOW, "stale-cursor")
    fetch.assert_called_once_with(module.BLOG_FEEDS[source])
    assert [item.url for item in page.items] == [
        "https://example.org/at-cutoff",
        "https://example.org/new",
    ]
    assert page.items[0].published_at == WINDOW and page.cursor == "stale-cursor"


def test_empty_feed_and_failed_or_incomplete_feed_are_distinct():
    module = blog()
    adapter = module.curated_blog_adapters()["OpenAI"]
    cases = (
        (b"<html>Access restricted</html>", "malformed"),
        (rss(post("<link>/entry</link>", "")), "publication date"),
        (
            rss(post("", "<pubDate>Sun, 13 Dec 2026 00:00:00 GMT</pubDate>")),
            "primary URL",
        ),
    )
    for content, reason in cases:
        with patch.object(
            module, "_fetch_feed", return_value=(content, "https://example.org")
        ):
            with pytest.raises(ValueError, match=reason):
                adapter(WINDOW, None)

    with patch.object(
        module, "_fetch_feed", return_value=(rss(), "https://example.org")
    ):
        assert adapter(WINDOW, None).items == ()
        with pytest.raises(ValueError, match="timezone"):
            adapter(WINDOW.replace(tzinfo=None), None)


def test_blog_safety_limits_are_failures_and_fetch_uses_existing_guard():
    module = blog()
    fixture = rss(
        post("<link>/a</link>", "<pubDate>Sun, 13 Dec 2026 00:00:00 GMT</pubDate>")
    )
    with (
        patch.object(module, "_MAX_ARTICLES_PER_FEED", 0),
        patch.object(
            module, "_fetch_feed", return_value=(fixture, "https://example.org")
        ),
    ):
        with pytest.raises(ValueError, match="article limit"):
            module.curated_blog_adapters()["OpenAI"](WINDOW, None)

    url = module.BLOG_FEEDS["OpenAI"]
    response = Mock(status_code=200, url=url)
    response.iter_content.return_value = [b"a", b"bc"]
    context = Mock(
        __enter__=Mock(return_value=response), __exit__=Mock(return_value=False)
    )
    with patch.object(module, "_get", return_value=context) as get:
        assert module._fetch_feed(url) == (b"abc", url)
        get.assert_called_once_with(url, accept=module._FEED_ACCEPT)
        with patch.object(module, "_MAX_FEED_BYTES", 2):
            with pytest.raises(ValueError, match="size limit"):
                module._fetch_feed(url)
        response.status_code = 403
        with pytest.raises(ValueError, match="HTTP 200"):
            module._fetch_feed(url)
