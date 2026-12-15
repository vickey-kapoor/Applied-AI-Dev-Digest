"""Tests for article extraction.

The summarizer used to write five structured fields from a median of 273
characters of RSS teaser, and sometimes from nothing at all — the DeepMind post
announcing Gemini 4 Argon carried an empty summary, so the brief came from the
title alone. `availability` was a non-answer 39% of the time as a result.

Every failure here must return "" rather than raise, because the caller's
fallback is that same feed summary and a blog being down must not skip a day.
"""

import socket
from unittest.mock import MagicMock, patch

import pytest

from src import url_guard
from src.article_fetcher import (
    MIN_USEFUL_CHARS,
    attach_article_text,
    extract_text,
    fetch_article_text,
)
# Captured at import, before conftest's autouse fixture replaces the module
# attribute: the redirect walk is what these tests exercise, so they need the
# real thing rather than the "tests must not make real HTTP requests" guard.
from src.article_fetcher import _get as real_get
from src.url_guard import MAX_REDIRECTS, UnsafeUrlError


def _public_dns(host, port, *args, **kwargs):
    """Resolve any host to one public address, so no test needs a resolver."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))]

LONG = "This sentence carries enough words to count as a real paragraph of body text. "


def _page(body: str) -> str:
    return f"<html><head><title>t</title></head><body>{body}</body></html>"


class TestExtraction:
    def test_pulls_paragraph_text(self):
        text = extract_text(_page(f"<p>{LONG}</p><p>Second paragraph here now.</p>"))
        assert "real paragraph of body text" in text
        assert "Second paragraph here now." in text

    def test_drops_scripts_styles_and_furniture(self):
        markup = _page(
            "<nav>Home About Contact</nav>"
            "<script>var tracking = 1;</script>"
            "<style>.a{color:red}</style>"
            f"<p>{LONG}</p>"
            "<footer>Copyright notice here</footer>"
        )
        text = extract_text(markup)
        assert "real paragraph" in text
        for noise in ("tracking", "color:red", "Home About Contact", "Copyright notice"):
            assert noise not in text

    def test_prefers_article_container_over_page_chrome(self):
        """The scoped body is what removes most boilerplate on real sites."""
        markup = _page(
            "<p>Related posts you might enjoy reading next time around.</p>"
            f"<article><p>{LONG * 6}</p></article>"
            "<p>Subscribe to our newsletter for more updates weekly.</p>"
        )
        text = extract_text(markup)
        assert "real paragraph of body text" in text
        assert "Subscribe to our newsletter" not in text

    def test_falls_back_to_whole_page_when_nothing_is_marked_up(self):
        """Plenty of blogs mark up neither <article> nor <main>."""
        text = extract_text(_page(f"<div><p>{LONG * 6}</p></div>"))
        assert len(text) >= MIN_USEFUL_CHARS

    def test_unescapes_entities(self):
        text = extract_text(_page(f"<p>Context &amp; pricing are both stated. {LONG}</p>"))
        assert "Context & pricing" in text

    def test_single_word_fragments_are_dropped(self):
        """Icon labels and nav crumbs are single words and are never body text."""
        text = extract_text(_page("<p>Menu</p><p>Search</p>"))
        assert text == ""

    def test_malformed_markup_does_not_raise(self):
        assert isinstance(extract_text("<p>unclosed <div><span>" + LONG), str)

    def test_empty_markup_yields_empty_string(self):
        assert extract_text("") == ""


class TestFetching:
    def _response(self, body: str, status=200, content_type="text/html"):
        r = MagicMock()
        r.status_code = status
        r.headers = {"Content-Type": content_type}
        r.encoding = "utf-8"
        r.iter_content = lambda chunk_size=65536, decode_unicode=False: [body]
        r.__enter__ = lambda s: s
        r.__exit__ = MagicMock(return_value=False)
        return r

    @patch("src.article_fetcher._get")
    def test_returns_extracted_text(self, mock_get):
        mock_get.return_value = self._response(_page(f"<article><p>{LONG * 8}</p></article>"))
        assert "real paragraph of body text" in fetch_article_text("https://lab.example/post")

    @patch("src.article_fetcher._get")
    def test_non_200_falls_back(self, mock_get):
        """A plain non-200 (no Cloudflare challenge) is a fallback, not a crash."""
        mock_get.return_value = self._response("<p>blocked</p>", status=403)
        assert fetch_article_text("https://openai.com/index/x") == ""

    @patch("src.article_fetcher._fetch_via_reader", return_value="")
    @patch("src.article_fetcher._get")
    def test_cloudflare_challenge_tries_the_reader_proxy(self, mock_get, mock_reader):
        """A 403 carrying cf-mitigated routes to the reader proxy fallback."""
        r = self._response("<p>blocked</p>", status=403)
        r.headers = {"Content-Type": "text/html", "cf-mitigated": "challenge"}
        mock_get.return_value = r
        fetch_article_text("https://openai.com/index/x")
        mock_reader.assert_called_once_with("https://openai.com/index/x")

    @patch("src.article_fetcher._fetch_via_reader", return_value=LONG * 10)
    @patch("src.article_fetcher._get")
    def test_cloudflare_challenge_returns_reader_text(self, mock_get, mock_reader):
        r = self._response("<p>blocked</p>", status=403)
        r.headers = {"Content-Type": "text/html", "cf-mitigated": "challenge"}
        mock_get.return_value = r
        assert "real paragraph of body text" in fetch_article_text("https://openai.com/index/x")

    @patch("src.article_fetcher._get")
    def test_non_html_falls_back(self, mock_get):
        mock_get.return_value = self._response("%PDF-1.4", content_type="application/pdf")
        assert fetch_article_text("https://lab.example/paper.pdf") == ""

    @patch("src.article_fetcher._get")
    def test_thin_extraction_falls_back(self, mock_get):
        """A cookie wall or JS shell parses fine but says nothing; prefer the feed."""
        mock_get.return_value = self._response(_page("<p>Accept all cookies please</p>"))
        assert fetch_article_text("https://lab.example/post") == ""

    @patch("src.article_fetcher._get", side_effect=Exception("connection reset"))
    def test_network_failure_falls_back(self, mock_get):
        assert fetch_article_text("https://lab.example/post") == ""

    def test_non_http_urls_are_not_fetched(self):
        for url in ("", "file:///etc/passwd", "ftp://host/x", "javascript:alert(1)"):
            assert fetch_article_text(url) == ""

    @patch("src.article_fetcher._get")
    def test_oversized_response_is_capped_not_streamed_forever(self, mock_get):
        r = MagicMock()
        r.status_code = 200
        r.headers = {"Content-Type": "text/html"}
        r.encoding = "utf-8"
        chunk = "<p>" + LONG * 200 + "</p>"
        # An endless body: the cap must stop the read.
        r.iter_content = lambda chunk_size=65536, decode_unicode=False: iter(lambda: chunk, None)
        r.__enter__ = lambda s: s
        r.__exit__ = MagicMock(return_value=False)
        mock_get.return_value = r

        text = fetch_article_text("https://lab.example/huge")
        from src.article_fetcher import MAX_ARTICLE_CHARS
        assert 0 < len(text) <= MAX_ARTICLE_CHARS


class TestReaderProxy:
    """The reader-proxy fallback for Cloudflare-challenged pages."""

    def _reader(self, text: str, status=200):
        r = MagicMock()
        r.status_code = status
        r.text = text
        return r

    @patch("src.article_fetcher.requests.get")
    def test_returns_body_after_the_marker(self, mock_get):
        from src.article_fetcher import _fetch_via_reader
        payload = f"Title: X\nURL Source: https://openai.com/index/x\nMarkdown Content:\n{LONG * 10}"
        mock_get.return_value = self._reader(payload)
        body = _fetch_via_reader("https://openai.com/index/x")
        assert "real paragraph of body text" in body
        assert "URL Source:" not in body

    @patch("src.article_fetcher.requests.get")
    def test_thin_result_is_rejected(self, mock_get):
        from src.article_fetcher import _fetch_via_reader
        mock_get.return_value = self._reader("Markdown Content:\ntoo short")
        assert _fetch_via_reader("https://openai.com/index/x") == ""

    @patch("src.article_fetcher.requests.get")
    def test_non_200_from_proxy_is_empty(self, mock_get):
        from src.article_fetcher import _fetch_via_reader
        mock_get.return_value = self._reader(LONG * 10, status=503)
        assert _fetch_via_reader("https://openai.com/index/x") == ""

    @patch("src.article_fetcher.requests.get", side_effect=Exception("boom"))
    def test_proxy_failure_is_empty(self, mock_get):
        from src.article_fetcher import _fetch_via_reader
        assert _fetch_via_reader("https://openai.com/index/x") == ""

    def test_empty_proxy_url_disables_the_fallback(self, monkeypatch):
        import src.article_fetcher as af
        monkeypatch.setattr(af, "READER_PROXY_URL", "")
        assert af._fetch_via_reader("https://openai.com/index/x") == ""


class TestSummarizerInput:
    """The summarizer must prefer the article and fall back to the feed."""

    def test_article_text_is_preferred(self):
        from src.news_summarizer import _prepare_inputs
        _, _, body, _ = _prepare_inputs({
            "title": "T", "source": "S",
            "summary": "short feed teaser",
            "article_text": LONG * 10,
        })
        assert "real paragraph of body text" in body
        assert "short feed teaser" not in body

    def test_falls_back_to_the_feed_summary(self):
        from src.news_summarizer import _prepare_inputs
        _, _, body, _ = _prepare_inputs({
            "title": "T", "source": "S", "summary": "short feed teaser",
        })
        assert "short feed teaser" in body

    def test_article_budget_is_larger_than_the_feed_budget(self):
        """A 273-char budget was the whole problem; the article needs room."""
        from src.news_summarizer import ARTICLE_CHAR_BUDGET, SUMMARY_CHAR_BUDGET
        assert ARTICLE_CHAR_BUDGET > SUMMARY_CHAR_BUDGET


class TestInputLabelling:
    """The model is told which of the two it is reading.

    openai.com answers 403 to every non-browser client, so those items will keep
    arriving as ~150 characters. Labelling that "Article text" invited five
    confident fields written from two sentences.
    """

    def test_a_retrieved_article_is_labelled_as_one(self):
        from src.news_summarizer import FULL_TEXT_LABEL, _prepare_inputs
        *_, label = _prepare_inputs({"title": "T", "article_text": LONG * 10})
        assert label == FULL_TEXT_LABEL

    def test_a_feed_fallback_says_so(self):
        from src.news_summarizer import TEASER_LABEL, _prepare_inputs
        *_, label = _prepare_inputs({"title": "T", "summary": "short feed teaser"})
        assert label == TEASER_LABEL
        assert "could not be retrieved" in label

    def test_the_label_reaches_the_prompt(self):
        """A label the prompt never renders would be decoration."""
        import inspect
        from src import news_summarizer
        body = inspect.getsource(news_summarizer.summarize_release)
        assert "{body_label}: {description}" in body
        assert "Article text: {description}" not in body


class TestAttachArticleText:
    """Candidates are opened before ranking, not only the winner after it."""

    @patch("src.article_fetcher.fetch_article_with_provenance", return_value=("the body text", "direct"))
    def test_attaches_text_to_every_candidate(self, mock_fetch):
        items = [
            {"title": "a", "url": "https://lab.example/a"},
            {"title": "b", "url": "https://lab.example/b"},
        ]

        result = attach_article_text(items)

        assert [r["article_text"] for r in result] == ["the body text"] * 2
        assert mock_fetch.call_count == 2

    @patch("src.article_fetcher.fetch_article_with_provenance", return_value=("fetched", "direct"))
    def test_does_not_refetch_text_a_fetcher_already_supplied(self, mock_fetch):
        """The OpenAI changelog carries its own; its URL holds all 180 entries."""
        items = [
            {"title": "a", "url": "https://lab.example/a", "article_text": "own text"},
            {"title": "b", "url": "https://lab.example/b"},
        ]

        result = attach_article_text(items)

        assert result[0]["article_text"] == "own text"
        assert result[1]["article_text"] == "fetched"
        mock_fetch.assert_called_once_with("https://lab.example/b")

    @patch("src.article_fetcher.fetch_article_with_provenance", return_value=("", "direct"))
    def test_a_failed_fetch_leaves_the_item_on_its_summary(self, _mock_fetch):
        items = [{"title": "a", "url": "https://lab.example/a", "summary": "the blurb"}]

        result = attach_article_text(items)

        assert "article_text" not in result[0]
        assert result[0]["summary"] == "the blurb"

    @patch("src.article_fetcher.fetch_article_with_provenance", return_value=("body", "direct"))
    def test_order_survives_concurrent_fetching(self, _mock_fetch):
        items = [{"title": str(i), "url": f"https://lab.example/{i}"} for i in range(12)]

        result = attach_article_text(items)

        assert [r["title"] for r in result] == [str(i) for i in range(12)]

    @patch("src.article_fetcher.fetch_article_with_provenance", return_value=("body", "direct"))
    def test_does_not_mutate_the_input_items(self, _mock_fetch):
        item = {"title": "a", "url": "https://lab.example/a"}

        attach_article_text([item])

        assert "article_text" not in item

    @patch("src.article_fetcher.fetch_article_with_provenance")
    def test_skips_items_with_no_url(self, mock_fetch):
        result = attach_article_text([{"title": "a", "summary": "s"}])

        assert result == [{"title": "a", "summary": "s"}]
        mock_fetch.assert_not_called()


class TestSsrfGuard:
    """Where the fetcher is allowed to connect.

    Candidate URLs are third-party data — feeds, scraped listings, Hacker News,
    HF Papers — and this job runs with the Telegram, OpenAI and KV secrets in
    its environment. The guard itself is tested in test_url_guard.py; these
    tests pin that the fetcher actually consults it, on the URL handed in and
    on every redirect, and that a refusal is the same quiet fallback as a blog
    being down.
    """

    def _redirect(self, location: str, status=302):
        r = MagicMock()
        r.status_code = status
        r.headers = {"Location": location}
        r.is_redirect = True
        r.close = MagicMock()
        return r

    def _page_response(self, body: str):
        r = MagicMock()
        r.status_code = 200
        r.headers = {"Content-Type": "text/html"}
        r.encoding = "utf-8"
        r.is_redirect = False
        r.iter_content = lambda chunk_size=65536, decode_unicode=False: [body]
        r.__enter__ = lambda s: s
        r.__exit__ = MagicMock(return_value=False)
        return r

    @patch("src.article_fetcher.assert_fetchable")
    @patch("src.article_fetcher.requests.get")
    def test_every_hop_is_checked_and_requests_does_not_follow(self, mock_get, mock_check):
        """requests must not follow redirects itself: the guard has to see each one."""
        mock_get.side_effect = [
            self._redirect("https://lab.example/final"),
            self._page_response(_page(f"<article><p>{LONG * 8}</p></article>")),
        ]

        response = real_get("https://news.example/t/123")

        assert response.status_code == 200
        assert [call.args[0] for call in mock_check.call_args_list] == [
            "https://news.example/t/123",
            "https://lab.example/final",
        ]
        for call in mock_get.call_args_list:
            assert call.kwargs["allow_redirects"] is False

    @patch("src.article_fetcher.assert_fetchable")
    @patch("src.article_fetcher.requests.get")
    def test_a_relative_location_is_resolved_against_the_hop(self, mock_get, mock_check):
        mock_get.side_effect = [
            self._redirect("/the/post"),
            self._page_response(_page(f"<p>{LONG * 8}</p>")),
        ]

        real_get("https://lab.example/news/old")

        assert mock_check.call_args_list[1].args[0] == "https://lab.example/the/post"

    @patch("src.article_fetcher.requests.get")
    def test_a_redirect_into_a_private_address_is_refused(self, mock_get):
        """The way around a check made only on the URL that was handed in."""
        mock_get.return_value = self._redirect("http://169.254.169.254/latest/meta-data/")

        with patch.object(url_guard.socket, "getaddrinfo", _public_dns):
            with pytest.raises(UnsafeUrlError):
                real_get("https://lab.example/post")

    @patch("src.article_fetcher.requests.get")
    def test_a_redirect_loop_runs_out_of_budget(self, mock_get):
        mock_get.return_value = self._redirect("https://lab.example/again")

        with patch.object(url_guard.socket, "getaddrinfo", _public_dns):
            with pytest.raises(UnsafeUrlError, match="redirects"):
                real_get("https://lab.example/post")

        assert mock_get.call_count == MAX_REDIRECTS + 1

    @patch("src.article_fetcher.requests.get")
    def test_fetch_article_text_swallows_a_refusal_like_any_other_failure(self, mock_get):
        """A refused URL must not take the digest down: the feed summary stands."""
        mock_get.return_value = self._redirect("http://127.0.0.1:8000/admin")

        with patch("src.article_fetcher._get", real_get):
            with patch.object(url_guard.socket, "getaddrinfo", _public_dns):
                assert fetch_article_text("https://lab.example/post") == ""

    def test_a_private_target_is_rejected_before_any_request(self):
        """No socket, no resolver: the autouse _get patch would raise if called."""
        for url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:8000/admin",
            "http://10.0.0.5/",
            "http://user:pw@lab.example/post",
            "http://metadata.google.internal/",
        ):
            assert fetch_article_text(url) == ""

    @patch("src.article_fetcher.requests.get")
    def test_the_reader_proxy_is_not_asked_for_a_private_target(self, mock_get):
        """The proxy fetches on our behalf, so it is not a way around the guard."""
        from src.article_fetcher import _fetch_via_reader

        assert _fetch_via_reader("http://169.254.169.254/latest/meta-data/") == ""
        mock_get.assert_not_called()
