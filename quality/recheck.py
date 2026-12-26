"""Finish PRs whose label or review arrived after their evidence was archived.

Default-branch only. Reuses the archived measurements of the current head, so no
one has to rerun a workflow. Never merges and never accepts a failed gate: the
trusted controller repeats every check before it publishes a status.
"""
import json
import os
import subprocess
from pathlib import Path

import correction
from archive import load
from enforce import CONTEXT, current, enforce, inspect_tree, owner_approved
from report import api

REVIEW = "G07 review"


def settled(head):
    """The controller already accepted this head, or is deciding right now."""
    states = [row["state"] for row in api(f"/commits/{head}/statuses?per_page=100")
              if row["context"] == CONTEXT]
    return not states or states[0] != "failure"


def refresh(report, record):
    """Only a missing review can clear later. current() reads the live review."""
    if any(state != "PASS" for gate, state in report["gates"].items() if gate != REVIEW):
        return False
    report["gates"][REVIEW] = record["gates"][REVIEW[:3]] = "PASS"
    report["decision"] = "PASS"
    return True


def recheck(number, repo):
    pr = api(f"/pulls/{number}")
    head = pr["head"]["sha"]
    if (pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != "main"
            or (pr["head"]["repo"] or {}).get("full_name") != repo or number == correction.PR):
        return "not eligible"
    if settled(head):
        return "nothing to recheck"
    runs = api(f"/actions/workflows/quality.yml/runs?head_sha={head}&event=pull_request&per_page=100")
    runs = [r for r in runs["workflow_runs"] if number in [p["number"] for p in r["pull_requests"]]]
    if not runs:
        return "no evidence for this head"
    run = max(runs, key=lambda r: r["id"])
    if run["status"] != "completed" or run["conclusion"] != "success":
        return "checks have not succeeded"
    report, record = load(run, repo)
    if not refresh(report, record):
        return "a check failed"
    try:
        # Decide before writing, so waiting PRs do not collect failed statuses.
        live = current(record, repo)
        protected = inspect_tree(record, report["contract"]) is True
    except ValueError as reason:
        return str(reason)
    if protected and not owner_approved(live, record):
        return "waiting for the owner's label"
    enforce(report, record, run, repo, "merge" if api("")["allow_auto_merge"] else "check")
    return "accepted"


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repo = os.environ["GITHUB_REPOSITORY"]
    labeled = "pull_request" in event
    if labeled:
        numbers = [event["pull_request"]["number"]]
    else:
        numbers = [pr["number"] for pr in api("/pulls?state=open&base=main&per_page=100")]
    failed = False
    for number in numbers:
        try:
            print(f"PR #{number}: {recheck(number, repo)}")
        except (subprocess.SubprocessError, KeyError, ValueError, TypeError) as error:
            # One malformed PR must not stop the others.
            print(f"PR #{number}: {type(error).__name__}")
            failed = True
    # Expired evidence on an old PR must not turn every scheduled sweep red.
    if failed and labeled:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
