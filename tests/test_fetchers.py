"""Unit tests for blog fetcher module."""

import socket
from unittest.mock import patch, MagicMock

import pytest
import requests

from src.constants import REQUEST_TIMEOUT
from src.fetchers.blog_fetcher import fetch_blog_posts, _fetch_single_feed, _is_dev_relevant


def _mock_http_response(content: bytes = b"<rss/>"):
    resp = MagicMock()
    resp.content = content
    resp.raise_for_status = MagicMock()
    return resp


class TestBlogFetcher:
    """Tests for blog fetcher."""

    def test_fetch_single_feed_success(self, mock_blog_feed):
        """Test successful single feed fetching with bounded per-request timeout and active keywords."""
        with patch("src.fetchers.blog_fetcher.requests.get", return_value=_mock_http_response()) as mock_get, \
             patch("src.fetchers.blog_fetcher.feedparser.parse") as mock_parse:
            mock_response = MagicMock()
            mock_response.bozo = False
            mock_response.entries = mock_blog_feed["entries"]
            mock_parse.return_value = mock_response

            posts = _fetch_single_feed(
                "OpenAI",
                "https://openai.com/blog/rss.xml",
                5,
                filter_keywords=["GPT", "API"],
            )

            assert len(posts) == 1
            assert posts[0]["source"] == "OpenAI"
            assert posts[0]["type"] == "announcement"
            assert posts[0]["raw_summary"] == posts[0]["summary"]
            mock_get.assert_called_once()
            assert mock_get.call_args[1]["timeout"] == REQUEST_TIMEOUT

    def test_fetch_single_feed_timeout(self):
        """Test single feed handles bounded HTTP timeout gracefully without hanging."""
        with patch("src.utils.retry.time.sleep", return_value=None), \
             patch("src.fetchers.blog_fetcher.requests.get", side_effect=requests.Timeout("timed out")):
            posts = _fetch_single_feed("Test Blog", "https://test.com/rss", 5)

            assert posts == []

    def test_fetch_blog_posts_aggregates_sources(self, mock_blog_feed):
        """Test that blog posts are aggregated from multiple sources."""
        with patch("src.fetchers.blog_fetcher._fetch_single_feed") as mock_fetch:
            mock_fetch.return_value = [
                {
                    "title": "Test Post",
                    "summary": "Test description about new API launch",
                    "url": "https://test.com/post",
                    "source": "Test Blog",
                    "published": "2024-01-15T00:00:00",
                    "type": "announcement",
                }
            ]

            posts = fetch_blog_posts(max_results=5)

            # Should be called for each blog feed (8 active feeds)
            assert mock_fetch.call_count == 8

    def test_fetch_single_feed_parse_error(self):
        """Test single feed handles parse errors gracefully."""
        with patch("src.fetchers.blog_fetcher.requests.get", return_value=_mock_http_response()), \
             patch("src.fetchers.blog_fetcher.feedparser.parse") as mock_parse:
            mock_response = MagicMock()
            mock_response.bozo = True
            mock_response.entries = []
            mock_parse.return_value = mock_response

            posts = _fetch_single_feed("Test Blog", "https://test.com/rss", 5)

            assert posts == []

    def test_fetch_single_feed_respects_max(self, mock_blog_feed):
        """Test that single feed respects max_per_source limit."""
        with patch("src.fetchers.blog_fetcher.requests.get", return_value=_mock_http_response()), \
             patch("src.fetchers.blog_fetcher.feedparser.parse") as mock_parse:
            mock_response = MagicMock()
            mock_response.bozo = False
            # Create multiple entries
            mock_response.entries = mock_blog_feed["entries"] * 10
            mock_parse.return_value = mock_response

            posts = _fetch_single_feed("OpenAI", "https://openai.com/blog/rss.xml", 2, filter_keywords=["GPT"])

            assert len(posts) <= 2


class TestDevRelevanceFilter:
    """Tests for _is_dev_relevant filtering."""

    def test_is_dev_relevant_accepts_computer_use_post(self):
        """Post with a computer-use keyword is accepted."""
        post = {"title": "New WebArena release for web agents", "summary": "browser automation and agent tooling"}
        assert _is_dev_relevant(post) is True

    def test_is_dev_relevant_rejects_partnership(self):
        """Post about partnership is rejected."""
        post = {"title": "We announce a partnership with Acme", "summary": "Exciting news"}
        assert _is_dev_relevant(post) is False

    def test_exclude_takes_precedence_over_include(self):
        """Post with both include and exclude keywords is rejected."""
        post = {"title": "API partnership announcement", "summary": "New API via partnership"}
        assert _is_dev_relevant(post) is False

    def test_no_keyword_match_rejected(self):
        """Generic post with no matching keywords is rejected."""
        post = {"title": "Our company vision for the future", "summary": "Thoughts on progress"}
        assert _is_dev_relevant(post) is False

    def test_filter_fails_closed_when_all_filtered(self, mock_blog_feed):
        """When all posts fail relevance or exclusion filters, return empty list (fail closed)."""
        with patch("src.fetchers.blog_fetcher.requests.get", return_value=_mock_http_response()), \
             patch("src.fetchers.blog_fetcher.feedparser.parse") as mock_parse:
            mock_response = MagicMock()
            mock_response.bozo = False
            entry = {
                "title": "Our company culture",
                "summary": "A day in the life at the office",
                "link": "https://test.com/post",
            }
            mock_response.entries = [entry]
            mock_parse.return_value = mock_response

            posts = _fetch_single_feed("TestBlog", "https://test.com/rss", 5)

            assert posts == []
