"""Serve the evaluation site's data, read from the public repository.

Uses only the standard library and needs no credentials. The CDN keeps each
answer for an hour, so the site follows the repository without a redeploy.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from io import BytesIO
import json
import re
import tarfile
from typing import Any
from urllib.request import Request, urlopen

REPO = "vickey-kapoor/applied-ai-dev-digest"
ARCHIVE = "https://codeload.github.com/" + REPO + "/tar.gz/refs/heads/{branch}"
MAX_ARCHIVE_BYTES = 40_000_000
MAX_FILE_BYTES = 5_000_000
FRESH = "public, max-age=0, s-maxage=3600, stale-while-revalidate=86400"

RECORDS = "data/digests.json"
LESSONS = "quality/lessons.json"
SUITES = {
    "regression": "evals/dataset.json",
    "holdout": "evals/holdout_dataset.json",
    "adversarial": "evals/adversarial_dataset.json",
    "scope": "evals/v2_scope_dataset.json",
    "scope holdout": "evals/v2_scope_holdout.json",
}
MAIN_FILES = {RECORDS, LESSONS, *SUITES.values()}

# Receipt metric -> (area, adversarial cases behind it, whether it counts failures)
SCORED = {
    "grounding": ("Grounding", "grounding_adversarial_cases", False),
    "ranker": ("Ranking", "ranker_malformed_cases", False),
    "false_positive_merges": ("Deduplication", "false_positive_dedup_pairs", True),
    "starvation_failures": ("Starvation", "candidate_starvation_batches", True),
}
LESSON_FIELDS = (
    "id",
    "pr",
    "area",
    "observation",
    "invariant",
    "test",
    "failed",
    "corrected",
)


def download(branch: str) -> bytes:
    request = Request(
        ARCHIVE.format(branch=branch), headers={"User-Agent": "digest-evaluation-site"}
    )
    with urlopen(request, timeout=20) as response:
        body = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(body) > MAX_ARCHIVE_BYTES:
        raise ValueError(f"{branch} archive is too large")
    return body


def read_json(archive: bytes, wanted) -> dict[str, Any]:
    """Parse the JSON files whose repository path satisfies ``wanted``."""
    found = {}
    with tarfile.open(fileobj=BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            path = member.name.partition("/")[2]
            if not member.isfile() or not wanted(path):
                continue
            if member.size > MAX_FILE_BYTES:
                raise ValueError(f"{path} is too large")
            handle = tar.extractfile(member)
            if handle is not None:
                found[path] = json.loads(handle.read())
    return found


def digest_days(document: dict[str, Any]) -> list[dict[str, Any]]:
    days = []
    for entry in document["digests"]:
        status, reason = entry.get("delivery_status"), entry.get("abstention_reason")
        if status == "ambiguous_delivery":
            outcome = "unconfirmed"
        elif entry.get("telegram_sent") or status == "delivered":
            outcome = "delivered"
        elif status == "failed":
            outcome = "unsent"
        elif reason and re.fullmatch(r"[a-z]+(_[a-z]+)+", reason):
            # The pipeline writes its own stops as codes; the editor writes prose.
            outcome = "held"
        elif reason:
            outcome = "quiet"
        else:
            outcome = "unsent"
        days.append(
            {
                "date": entry.get("local_date") or entry["date"],
                "outcome": outcome,
                "reason": entry.get("failure_reason")
                if outcome == "unsent"
                else reason,
                "sent": bool(entry.get("telegram_sent")),
                "articles": entry.get("papers_fetched"),
                "run": entry.get("workflow_run_id"),
            }
        )
    return sorted(days, key=lambda day: day["date"])


def frozen_cases(files: dict[str, Any]) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []

    def add(suite, area, identifier, name, expected, scored, url=None):
        cases.append(
            {
                "id": identifier,
                "suite": suite,
                "area": area,
                "name": name,
                "expected": expected,
                "scored": scored,
                "url": url,
            }
        )

    for suite in ("regression", "holdout"):
        data = files[SUITES[suite]]
        for row in data["items"]:
            expected = "Include" if row["gold_decision"] == "include" else "Leave out"
            item = row["item"]
            add(
                suite,
                "Selection",
                row["id"],
                item["title"],
                expected,
                "group",
                item.get("url"),
            )
        for row in data["grounding_cases"]:
            kind = (row.get("expected_violation_type") or "").replace("_", " ")
            expected = (
                "Accept"
                if row["expected_pass"]
                else f"Reject: {kind}"
                if kind
                else "Reject"
            )
            add(
                suite,
                "Grounding",
                row["id"],
                row["item"]["title"],
                expected,
                "none",
                row["item"].get("url"),
            )
        for row in data["quiet_day_batches"]:
            add(
                suite,
                "Quiet days",
                row["id"],
                row["description"],
                "Send nothing",
                "none",
            )
        for row in data["dedup_batches"]:
            expected = f"Keep {row['expected_unique_count']}"
            add(suite, "Deduplication", row["id"], row["description"], expected, "none")

    data = files[SUITES["adversarial"]]
    for row in data["grounding_adversarial_cases"]:
        expected = "Accept" if row["expected_pass"] else "Reject"
        add("adversarial", "Grounding", row["id"], row["description"], expected, "case")
    for row in data["ranker_malformed_cases"]:
        expected = "Pick nothing" if row.get("expected_abstain") else "Reject the reply"
        add("adversarial", "Ranking", row["id"], row["description"], expected, "case")
    for row in data["false_positive_dedup_pairs"]:
        expected = f"Keep {row['expected_unique_count']}"
        add(
            "adversarial",
            "Deduplication",
            row["id"],
            row["description"],
            expected,
            "case",
        )
    for row in data["candidate_starvation_batches"]:
        title = row["expected_retained_title"]
        add(
            "adversarial",
            "Starvation",
            row["id"],
            title,
            "Keep in the shortlist",
            "case",
        )

    for suite in ("scope", "scope holdout"):
        for row in files[SUITES[suite]]["cases"]:
            expected = (
                str(row["expected"]).replace("_", " ").replace("-", " ").capitalize()
            )
            add(suite, "Editorial scope", row["id"], row["source"], expected, "run")
    return cases


def evaluation_run(receipt: dict[str, Any], totals: dict[str, int]) -> dict[str, Any]:
    """Keep the proposed change's side of each [before, after] pair."""
    metrics = {name: pair[1] for name, pair in receipt["metrics"].items()}
    areas = {}
    for metric, (area, _, counts_failures) in SCORED.items():
        if metric in metrics:
            total, value = totals[area], int(metrics[metric])
            areas[area] = [total - value if counts_failures else value, total]
    # Documentation runs hold one entry: the tests on the proposed change.
    tests = receipt["counts"][-1] if receipt["counts"] else {}
    return {
        "id": f"{receipt['run']}-{receipt['attempt']}",
        "run": receipt["run"],
        "pr": receipt["pr"],
        "head": receipt["head"],
        "at": receipt["created_at"],
        "gates": receipt["gates"],
        "areas": areas,
        "selection": {name: value for name, value in metrics.items() if "." in name},
        "tests": [
            tests.get("passed", 0),
            tests.get("failure", 0) + tests.get("error", 0),
        ],
        "coverage": receipt["coverage"][1] if len(receipt["coverage"]) == 2 else None,
    }


def build(main_archive: bytes, evidence_archive: bytes) -> dict[str, Any]:
    files = read_json(main_archive, MAIN_FILES.__contains__)
    missing = MAIN_FILES - files.keys()
    if missing:
        raise ValueError(f"missing from main: {', '.join(sorted(missing))}")
    receipts = read_json(evidence_archive, re.compile(r"runs/[^/]+\.json").fullmatch)
    adversarial = files[SUITES["adversarial"]]
    totals = {area: len(adversarial[key]) for area, key, _ in SCORED.values()}
    runs = [evaluation_run(receipt, totals) for receipt in receipts.values()]
    return {
        "repo": REPO,
        "days": digest_days(files[RECORDS]),
        "runs": sorted(runs, key=lambda run: (run["at"], run["id"])),
        "cases": frozen_cases(files),
        "lessons": [
            {key: row.get(key) for key in LESSON_FIELDS} for row in files[LESSONS]
        ][::-1],
    }


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            status, cache = 200, FRESH
            payload = build(download("main"), download("quality-evidence"))
        except Exception as error:  # Any failure must stay out of the cache.
            print(f"data unavailable: {type(error).__name__}: {error}")
            status, cache, payload = (
                502,
                "no-store",
                {"error": "The repository could not be read."},
            )
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
