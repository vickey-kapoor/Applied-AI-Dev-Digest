"""What a visitor sees on the evaluation site, driven through its real script."""

import json
from pathlib import Path
import shutil
import subprocess

HARNESS = Path(__file__).with_name("dashboard_page.js")


def run(identifier, pr, tests_failed, grounding):
    return {
        "id": identifier,
        "run": 1,
        "pr": pr,
        "head": "abc",
        "at": f"2026-12-2{pr}T18:00:00Z",
        "gates": {
            "G01": "PASS",
            "G03": "FAIL" if tests_failed else "PASS",
            "G07": "BLOCKED",
        },
        "areas": {"Grounding": [grounding, 12]},
        "selection": {},
        "tests": [100, tests_failed],
        "coverage": 95,
    }


def case(identifier, area, suite, name):
    return {
        "id": identifier,
        "area": area,
        "suite": suite,
        "name": name,
        "expected": "Reject",
        "scored": "case",
        "url": None,
    }


def lesson(area, observation):
    keys = ("id", "invariant", "test", "failed", "corrected")
    return {
        **dict.fromkeys(keys, "x"),
        "pr": 5,
        "area": area,
        "observation": observation,
    }


def day(date, outcome, reason=None):
    return {
        "date": date,
        "outcome": outcome,
        "reason": reason,
        "sent": outcome == "delivered",
        "articles": 3,
        "run": "9",
    }


DATA = {
    "repo": "owner/repo",
    "runs": [run("first", 6, 2, 11), run("second", 7, 0, 12)],
    "days": [
        day("2026-12-24", "delivered"),
        day("2026-12-26", "unsent", "fetch_failed:Timeout"),
    ],
    "cases": [
        case("c1", "Grounding", "holdout", "Invented speedup"),
        case("c2", "Ranking", "adversarial", "Broken reply"),
    ],
    "lessons": [lesson("delivery", "Sent twice"), lesson("grounding", "Wrong number")],
}


def visit(*steps, data=DATA):
    node = shutil.which("node")
    assert node, "Node.js is needed to run the page's script"
    given = json.dumps({"data": data, "steps": steps})
    done = subprocess.run(
        [node, str(HARNESS)],
        input=given,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_page_opens_on_the_latest_run_and_can_step_back():
    latest, earlier = visit(["click", "Earlier run"])
    assert latest["section"] == "#review"
    assert "12 / 12" in latest["page"] and "PR #7, Sun, Dec 27, 2026." in latest["page"]
    assert (
        "11 / 12" in earlier["page"] and "PR #6, Sat, Dec 26, 2026." in earlier["page"]
    )


def test_page_leaves_unscored_areas_unscored():
    (view,) = visit()
    assert view["page"].count("Not scored") == 5


def test_page_switches_between_offline_and_production():
    _, production, offline = visit(
        ["click", "Production"], ["click", "Offline evaluation"]
    )
    assert "Recorded cause: fetch failed:Timeout" in production["page"]
    assert "No record" in production["page"], "the missing 25 December must be visible"
    assert "Evaluation breakdown" not in production["page"]
    assert "Evaluation breakdown" in offline["page"]


def test_page_compares_two_chosen_runs():
    _, opened, same, closed = visit(
        ["click", "Compare runs"], ["set", "First run", "second"], ["click", "Close"]
    )
    assert (
        "11 / 12 12 / 12" in opened["dialog"] and "Tests failed 2 0" in opened["dialog"]
    )
    assert "12 / 12 12 / 12" in same["dialog"] and "Tests failed 0 0" in same["dialog"]
    assert closed["dialog"] is None


def test_page_filters_frozen_cases():
    _, every, area, both, search = visit(
        ["open", "#cases"],
        ["set", "Area", "Ranking"],
        ["set", "Set", "holdout"],
        ["set", "Search cases", "nothing like this"],
    )
    assert every["section"] == "#cases" and "2 cases" in every["page"]
    assert (
        "1 case " in area["page"]
        and "Broken reply" in area["page"]
        and "Invented speedup" not in area["page"]
    )
    assert "0 cases" in both["page"] and "0 cases" in search["page"]


def test_page_searches_frozen_cases_without_regard_to_case():
    *_, found = visit(["open", "#cases"], ["set", "Search cases", "INVENTED"])
    assert "Invented speedup" in found["page"] and "Broken reply" not in found["page"]


def test_page_filters_past_failures():
    _, every, delivery = visit(["open", "#history"], ["set", "Area", "delivery"])
    assert "Sent twice" in every["page"] and "Wrong number" in every["page"]
    assert "Sent twice" in delivery["page"] and "Wrong number" not in delivery["page"]


def test_page_says_when_results_cannot_be_loaded():
    (view,) = visit(data=None)
    assert "could not be loaded" in view["page"]
