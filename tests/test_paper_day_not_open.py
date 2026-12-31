"""Hugging Face refuses today's list until it opens, some time after midnight UTC."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.fetchers import expanded_registry as registry

SLOT = datetime(2026, 12, 31, 2, tzinfo=timezone.utc)
START = SLOT - timedelta(hours=72)


def refusal(latest):
    # As returned by the site on 31-Dec-2026 at 02:11 UTC.
    return json.dumps(
        {
            "error": '✖ "date" must be less than or equal to '
            f'"{latest}T00:00:00.000Z"\n  → at date'
        },
        ensure_ascii=False,
    )


class Response:
    def __init__(self, url, status, body):
        self.url, self.status_code, self.body = url, status, body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, chunk_size):
        for at in range(0, len(self.body), chunk_size):
            yield self.body[at : at + chunk_size]


@pytest.fixture
def site(monkeypatch):
    """Serve one paper a day, except for the days given another answer."""

    def start(**answers):
        asked = []

        def get(url, accept):
            day = url.rsplit("=", 1)[1]
            asked.append(day)
            number = day.replace("-", "")[-4:]
            paper = {
                "paper": {"id": f"2612.0{number}"},
                "publishedAt": f"{day}T01:00:00.000Z",
            }
            status, body = answers.get(
                "d" + day.replace("-", ""), (200, json.dumps([paper]))
            )
            return Response(url, status, body)

        monkeypatch.setattr(registry, "_get", get)
        return asked

    return start


def collect():
    try:
        page = registry.expanded_adapters()["HF Papers"](START, None)
    except ValueError:
        return "failed"
    return [item.url.rsplit("/", 1)[1] for item in page.items]


def test_a_day_that_has_not_opened_yet_is_empty(site):
    asked = site(d20261231=(400, refusal("2026-12-30")))
    assert collect() == ["2612.01229", "2612.01230"]
    assert asked == ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]


@pytest.mark.parametrize(
    "answers",
    [
        # The listing stopped moving a day earlier.
        {
            "d20261230": (400, refusal("2026-12-29")),
            "d20261231": (400, refusal("2026-12-29")),
        },
        {"d20261231": (400, refusal("2026-12-29"))},
        # An older day is refused although the newest one would answer.
        {"d20261230": (400, refusal("2026-12-29"))},
        {"d20261231": (400, '{"error": "Bad request"}')},
        {"d20261231": (400, "not json")},
        {"d20261231": (400, "[]")},
        {"d20261231": (429, refusal("2026-12-30"))},
        {"d20261231": (500, refusal("2026-12-30"))},
        {"d20261231": (400, " " * 5_000 + refusal("2026-12-30"))},
    ],
)
def test_any_other_refusal_still_fails_the_source(site, answers):
    site(**answers)
    assert collect() == "failed"
