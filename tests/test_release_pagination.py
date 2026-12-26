"""Regression coverage for complete, bounded GitHub release scans."""

import json
from datetime import datetime, timedelta, timezone
import importlib.util

import pytest
import requests

from src.constants import GITHUB_REPOS

START = datetime(2026, 12, 18, tzinfo=timezone.utc)
PUBLISHED = START + timedelta(hours=1)
REPO = GITHUB_REPOS[0]


def registry_module():
    spec = importlib.util.find_spec("src.fetchers.expanded_registry")
    assert spec is not None, "the expanded release adapter is not available"
    from src.fetchers import expanded_registry

    return expanded_registry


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
    registry = registry_module()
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
    registry = registry_module()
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
    registry = registry_module()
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
    registry = registry_module()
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


def test_release_pagination_rejects_unbounded_request_inputs(monkeypatch):
    registry = registry_module()
    for repo, page in (("attacker/repo", 1), (REPO, 0), (REPO, True)):
        with pytest.raises(ValueError, match="release page request"):
            registry._release_page_url(repo, page)
    with pytest.raises(ValueError, match="pagination URL"):
        registry._validate_release_url(
            "https://api.github.com/repos/owner/repo/releases?page=wat&per_page=100",
            REPO,
            2,
        )
    with pytest.raises(ValueError, match="pagination URL"):
        registry._validate_release_url("https://[invalid", REPO, 2)


def test_release_pagination_requires_aware_start_and_clean_token(monkeypatch):
    registry = registry_module()
    monkeypatch.delenv(registry._RELEASES_TOKEN_ENV, raising=False)
    with pytest.raises(ValueError, match="lookback timezone"):
        registry._github_release_rows(REPO, START.replace(tzinfo=None))
    with pytest.raises(ValueError, match="incomplete.*token missing"):
        registry._github_release_rows(REPO, START)
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "bad\ntoken")
    with pytest.raises(ValueError, match="credential"):
        registry._github_release_rows(REPO, START)


@pytest.mark.parametrize(
    "response,status,error,match",
    [
        (FakeResponse([]), 500, ValueError, "unavailable"),
        (FakeResponse({}), 200, ValueError, "listing"),
        (FakeResponse([{"published_at": None}]), 200, ValueError, "publication date"),
        (
            FakeResponse([dict(release("v1.0.0"), draft=None)]),
            200,
            ValueError,
            "release status",
        ),
    ],
)
def test_release_pagination_rejects_bad_responses(
    monkeypatch, response, status, error, match
):
    registry = registry_module()
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    response.status_code = status
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)
    with pytest.raises(error, match=match):
        registry._github_release_rows(REPO, START)
    assert response.closed


def test_release_pagination_rejects_malformed_payload_links_and_chunks(monkeypatch):
    registry = registry_module()
    monkeypatch.setenv(registry._RELEASES_TOKEN_ENV, "test-token")
    response = FakeResponse([])
    response.links = None
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)
    with pytest.raises(ValueError, match="pagination"):
        registry._github_release_rows(REPO, START)
    assert response.closed

    response = FakeResponse([])
    response.links = {"next": {"url": None}}
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)
    with pytest.raises(ValueError, match="pagination"):
        registry._github_release_rows(REPO, START)
    assert response.closed

    response = FakeResponse([])
    response.content = "not bytes"
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)
    with pytest.raises(ValueError, match="response"):
        registry._github_release_rows(REPO, START)
    assert response.closed

    response = FakeResponse([])
    monkeypatch.setattr(registry, "_MAX_RELEASE_PAGE_BYTES", 1)
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)
    with pytest.raises(ValueError, match="byte limit"):
        registry._github_release_rows(REPO, START)
    assert response.closed
