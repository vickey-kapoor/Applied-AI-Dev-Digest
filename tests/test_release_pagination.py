"""Regression coverage for complete, bounded GitHub release scans."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from src.constants import GITHUB_REPOS
from src.fetchers import expanded_registry

START = datetime(2026, 12, 18, tzinfo=timezone.utc)
PUBLISHED = START + timedelta(hours=1)
REPO = GITHUB_REPOS[0]


def release(tag, published_at=PUBLISHED):
    return {
        "draft": False,
        "prerelease": False,
        "published_at": published_at.isoformat(),
        "tag_name": tag,
        "body": "A substantive release note. " * 10,
    }


class FakeResponse:
    def __init__(self, rows, next_url=None):
        self.status_code = 200
        self.is_redirect = False
        self.links = {"next": {"url": next_url}} if next_url else {}
        self.content = json.dumps(rows).encode()
        self.closed = False

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        self.closed = True


def test_release_pagination_finds_recent_publication_after_old_page(monkeypatch):
    registry = expanded_registry
    token_env = getattr(registry, "_RELEASES_TOKEN_ENV", "SHADOW_GITHUB_RELEASES_TOKEN")
    monkeypatch.setenv(token_env, "test-token")
    old = release("v1.0.0", START - timedelta(seconds=1))
    recent = release("v2.0.0")
    page_one = [dict(old, tag_name=f"old-{index}") for index in range(100)]
    next_url = "https://api.github.com/repositories/123/releases?page=2&per_page=100"
    responses = [FakeResponse(page_one, next_url), FakeResponse([recent])]
    requested = []

    def get(url, **kwargs):
        requested.append((url, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(
        registry,
        "_read",
        lambda url, _accept: json.dumps(page_one[:30] if "page=1" in url else [recent]),
    )
    adapter = registry.expanded_adapters()[f"GitHub:{REPO}"]
    result = adapter(START, None)
    assert [item.url.rsplit("/", 1)[1] for item in result.items] == ["v2.0.0"]
    assert [url for url, _ in requested] == [
        registry._release_page_url(REPO, 1),
        registry._release_page_url(REPO, 2),
    ]
    assert all(kwargs["allow_redirects"] is False for _, kwargs in requested)


def test_release_pagination_probes_after_full_terminal_page(monkeypatch):
    registry = expanded_registry
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    responses = [
        FakeResponse([release(f"v{index}.0.0") for index in range(100)]),
        FakeResponse([]),
    ]
    requested = []

    def get(url, **kwargs):
        requested.append(url)
        return responses.pop(0)

    monkeypatch.setattr(requests, "get", get)
    rows = registry._github_release_rows(REPO, START)
    assert len(rows) == 100
    assert requested == [
        registry._release_page_url(REPO, 1),
        registry._release_page_url(REPO, 2),
    ]


def test_release_pagination_fails_closed_on_page_cap(monkeypatch):
    registry = expanded_registry
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    monkeypatch.setattr(registry, "_MAX_RELEASE_PAGES", 1)
    response = FakeResponse(
        [release("v1.0.0")],
        "https://api.github.com/repositories/123/releases?page=2&per_page=100",
    )
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)
    with pytest.raises(ValueError, match="page limit"):
        registry._github_release_rows(REPO, START)
    assert response.closed


def test_release_pagination_rejects_untrusted_continuation_without_following_it(
    monkeypatch,
):
    registry = expanded_registry
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    response = FakeResponse(
        [release("v1.0.0")],
        "https://attacker.invalid/repos/other/repo/releases?per_page=100&page=2",
    )
    requested = []

    def get(url, **kwargs):
        requested.append((url, kwargs))
        return response

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(ValueError, match="pagination URL"):
        registry._github_release_rows(REPO, START)
    assert len(requested) == 1
    assert requested[0][0] == registry._release_page_url(REPO, 1)
    assert response.closed
