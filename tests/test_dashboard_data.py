"""The evaluation site's data comes straight from repository files."""

from functools import cache
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


@cache
def site() -> Any:
    """Load on first use: on revisions without the site, these tests fail, not error."""
    source = ROOT / "dashboard" / "api" / "data.py"
    spec = importlib.util.spec_from_file_location("dashboard_data", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def archive(files):
    packed = BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for path, content in files.items():
            body = (
                content if isinstance(content, bytes) else json.dumps(content).encode()
            )
            member = tarfile.TarInfo("repo-main/" + path)
            member.size = len(body)
            tar.addfile(member, BytesIO(body))
    return packed.getvalue()


def main_archive():
    return archive({path: (ROOT / path).read_bytes() for path in site().MAIN_FILES})


def receipt(**changes):
    return {
        "run": 7,
        "attempt": 1,
        "pr": 12,
        "head": "abc",
        "created_at": "2026-12-28T06:11:57Z",
        "gates": {"G01": "PASS", "G07": "BLOCKED"},
        "metrics": {
            "grounding": [12, 11],
            "ranker": [6, 6],
            "false_positive_merges": [0, 2],
            "starvation_failures": [0, 1],
            "holdout.all_relevant_recall": [1, 0.5],
        },
        "counts": [
            {"passed": 9, "failure": 9, "error": 0},
            {"passed": 20, "failure": 1, "error": 2},
        ],
        "coverage": [90, 91.5],
        **changes,
    }


def build(*receipts):
    evidence = {f"runs/{row['run']}-{row['attempt']}.json": row for row in receipts}
    return site().build(main_archive(), archive({"README.md": b"not json", **evidence}))


def test_dashboard_reads_the_repository_as_it_is():
    data = build(receipt())
    evals = [
        json.loads((ROOT / path).read_text(encoding="utf-8"))
        for path in site().SUITES.values()
    ]
    expected = sum(
        len(rows)
        for doc in evals
        for rows in doc.values()
        if isinstance(rows, list) and rows and "id" in rows[0]
    )
    assert len(data["cases"]) == expected
    assert len(data["lessons"]) == len(
        json.loads((ROOT / site().LESSONS).read_text(encoding="utf-8"))
    )
    assert len(data["days"]) == len(
        json.loads((ROOT / site().RECORDS).read_text(encoding="utf-8"))["digests"]
    )


def test_dashboard_run_shows_the_proposed_change_and_not_main():
    (run,) = build(receipt())["runs"]
    assert run["areas"] == {
        "Grounding": [11, 12],
        "Ranking": [6, 6],
        "Deduplication": [3, 5],
        "Starvation": [0, 1],
    }
    assert run["selection"] == {"holdout.all_relevant_recall": 0.5}
    assert run["tests"] == [20, 3]
    assert run["coverage"] == 91.5


def test_dashboard_documentation_run_claims_no_scores():
    (run,) = build(receipt(metrics={}, coverage=[]))["runs"]
    assert run["areas"] == {} and run["selection"] == {} and run["coverage"] is None


def test_dashboard_runs_are_in_time_order():
    later = receipt(run=1, created_at="2026-12-29T00:00:00Z")
    assert [run["run"] for run in build(later, receipt())["runs"]] == [7, 1]


@pytest.mark.parametrize(
    "entry, outcome",
    [
        ({"telegram_sent": True}, "delivered"),
        (
            {"telegram_sent": True, "delivery_status": "ambiguous_delivery"},
            "unconfirmed",
        ),
        (
            {"delivery_status": "skipped", "abstention_reason": "nothing met the bar"},
            "quiet",
        ),
        (
            {
                "delivery_status": "skipped",
                "abstention_reason": "grounding_not_verified",
            },
            "held",
        ),
        ({"delivery_status": "failed", "abstention_reason": "send failed"}, "unsent"),
        ({"telegram_sent": False}, "unsent"),
    ],
)
def test_dashboard_day_outcomes(entry, outcome):
    (day,) = site().digest_days({"digests": [{"date": "2026-12-27", **entry}]})
    assert day["outcome"] == outcome


def test_dashboard_keeps_the_recorded_cause_of_a_failed_day():
    entry = {
        "date": "2026-12-27",
        "delivery_status": "failed",
        "failure_reason": "fetch_failed:Timeout",
    }
    (day,) = site().digest_days({"digests": [entry]})
    assert (day["outcome"], day["reason"]) == ("unsent", "fetch_failed:Timeout")


def test_dashboard_documentation_run_keeps_its_only_test_count():
    only = [{"passed": 20, "failure": 1, "error": 2}]
    (run,) = build(receipt(metrics={}, coverage=[], counts=only))["runs"]
    assert run["tests"] == [20, 3]


def test_dashboard_refuses_an_incomplete_repository():
    with pytest.raises(ValueError, match="missing from main"):
        site().build(archive({site().LESSONS: []}), archive({}))


def respond(monkeypatch, download):
    monkeypatch.setattr(site(), "download", download)
    headers = {}
    fake = SimpleNamespace(
        wfile=BytesIO(),
        send_response=lambda status: headers.update(status=status),
        send_header=headers.__setitem__,
        end_headers=lambda: None,
    )
    site().handler.do_GET(fake)
    return headers, json.loads(fake.wfile.getvalue())


def test_dashboard_caches_answers_but_never_failures(monkeypatch):
    archives = {
        "main": main_archive(),
        "quality-evidence": archive({"runs/7-1.json": receipt()}),
    }
    headers, body = respond(monkeypatch, archives.__getitem__)
    assert headers["status"] == 200 and "s-maxage=3600" in headers["Cache-Control"]
    assert body["runs"][0]["pr"] == 12

    def unavailable(branch):
        raise OSError("secret detail")

    headers, body = respond(monkeypatch, unavailable)
    assert headers["status"] == 502 and headers["Cache-Control"] == "no-store"
    assert "secret" not in json.dumps(body)
