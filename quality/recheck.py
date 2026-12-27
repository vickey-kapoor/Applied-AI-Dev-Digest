"""Finish waiting PRs from the default branch, without a person.

A label or review can arrive after the evidence was archived, and every merge
leaves the other branches behind main. This reuses the archived measurements of
a current head, and updates one stale branch at a time and starts its checks.
It never merges and never accepts a failed gate: the trusted controller repeats
every check before it publishes a status.
"""
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import correction
from archive import load
from enforce import APPROVAL, CONTEXT, EVENTS, approval_runs, current, enforce, inspect_tree, owner_approved
from measure import git
from plan import POLICY
from report import api, review
from reviews import lineage, merged_tree
from routine import spending

REVIEW = "G07 review"
NONE = "no evidence for this head"
WAITING = "waiting for the owner's cost approval"
TURN = "waiting for its turn"
UNKNOWN = "mergeability not known yet"
SWEEP = "recheck-quality.yml"


def settled(head):
    """The controller already accepted this head, or is deciding right now."""
    rows = [row for row in api(f"/commits/{head}/statuses?per_page=100") if row["context"] == CONTEXT]
    if not rows or rows[0]["state"] == "failure":
        return False
    # Both controller jobs stop within 10 minutes. An older pending is abandoned.
    age = datetime.now(timezone.utc) - datetime.fromisoformat(rows[0]["created_at"])
    return rows[0]["state"] != "pending" or age < timedelta(minutes=15)


def refresh(report, record):
    """Only a missing review can clear later. current() reads the live review."""
    docs = report.get("path") == record.get("path") == "docs"
    if any(state != ("N/A" if docs and gate == "G04 evaluation" else "PASS")
           for gate, state in report["gates"].items() if gate != REVIEW):
        return False
    report["gates"][REVIEW] = record["gates"][REVIEW[:3]] = "PASS"
    report["decision"] = "PASS"
    return True


def eligible(pr, repo):
    return (pr["state"] == "open" and not pr["draft"] and pr["base"]["ref"] == "main"
            and (pr["head"]["repo"] or {}).get("full_name") == repo and pr["number"] != correction.PR)


def evidence(pr, repo):
    """The newest finished evidence for this head, or the reason there is none."""
    head = pr["head"]["sha"]
    runs = [run for run in api(f"/actions/workflows/quality.yml/runs?head_sha={head}&per_page=100")["workflow_runs"]
            if run["event"] in EVENTS and run["conclusion"] not in ("cancelled", "action_required", "skipped")]
    if not runs:
        return NONE
    run = max(runs, key=lambda r: r["id"])
    if run["status"] != "completed":
        return "checks are running"
    if run["conclusion"] != "success":
        return "a check failed"
    report, record = load(run, repo)
    if record["pr"] != pr["number"] or not refresh(report, record):
        return "a check failed"
    return report, record, run


def dispatch(repo, name, body):
    subprocess.run(["gh", "api", "--input", "-", f"repos/{repo}/actions/workflows/{name}/dispatches"],
                   input=json.dumps(body).encode(), check=True, capture_output=True, timeout=30)


def as_owner(command, **options):
    """Run one write with the owner's token, so GitHub starts the PR's checks.

    Checks on anything the Actions token pushes or opens wait for a person to
    approve them. Without a working token the write still happens the old way.
    Returns the result and whether the owner's token made it.
    """
    options = dict(check=True, capture_output=True, timeout=30, **options)
    token = os.environ.get("MERGE_TOKEN")
    if token:
        try:
            return subprocess.run(command, env={**os.environ, "GH_TOKEN": token}, **options), True
        except subprocess.CalledProcessError as error:
            reason = " ".join((error.stderr or b"").decode(errors="replace").split())[-200:]
            print(f"::warning::MERGE_TOKEN was refused, so this PR may need a manual approval. {reason}")
    return subprocess.run(command, **options), False


def ask(pr, repo):
    """Ask the owner once for these changes, when nothing else is missing."""
    number, head = pr["number"], pr["head"]["sha"]
    if (not approval_runs(number, lineage(head))
            and review(number, head, pr["base"]["sha"], codex=True)[0] == "PASS"):
        dispatch(repo, APPROVAL, dict(ref="main", inputs=dict(pr=str(number), head=head)))
    return WAITING


def join(head, main):
    """A local merge of main for a branch whose only conflict is the lesson ledger."""
    try:
        tree = merged_tree(head, main)
        return tree and git(
            "-c", "user.name=github-actions[bot]",
            "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit-tree", tree, "-p", head, "-p", main, "-m", "Merge main and keep both sides' lessons")
    except (subprocess.SubprocessError, OSError):
        return None


def update(pr, repo, main, merge=None):
    """Merge main into one ready but stale branch, then start its checks."""
    number, old = pr["number"], pr["head"]["sha"]
    try:
        base = git("merge-base", main, old)
        cost = spending(base, old, POLICY["cost"], git)
    except subprocess.SubprocessError:
        return "history unavailable"
    if cost and not owner_approved(pr, dict(pr=number, head=old)):
        return ask(pr, repo)
    command = ["gh", "api", "--method", "PUT", f"repos/{repo}/pulls/{number}/update-branch",
               "-f", "expected_head_sha=" + old]
    if merge:
        # Never forced, so a commit that arrived meanwhile is kept.
        command = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                   "push", f"https://github.com/{repo}.git", f"{merge}:refs/heads/{pr['head']['ref']}"]
    _, owned = as_owner(command)
    if owned:
        return "updated"  # The push started the checks. A dispatch would repeat them.
    return "updated" if start(number, repo, main, old) else "branch updated, checks not started"


def start(number, repo, main, old=None):
    """Pushes made with the Actions token start nothing. A dispatch does."""
    for _ in range(12):
        time.sleep(5)
        new = api(f"/pulls/{number}")
        if (new["head"]["sha"] != old and new["mergeable"] is True and new["base"]["sha"] == main
                and [p["sha"] for p in api("/git/commits/" + new["merge_commit_sha"])["parents"]]
                == [main, new["head"]["sha"]]):
            break
    else:
        return False
    inputs = dict(pr=str(number), base=main, candidate=new["merge_commit_sha"])
    for name, body in (("ci.yml", {}), ("quality.yml", dict(inputs=inputs))):
        dispatch(repo, name, dict(body, ref=new["head"]["ref"]))
    return True


def recheck(number, repo, main, may_update=True):
    pr = api(f"/pulls/{number}")
    if not eligible(pr, repo):
        return "not eligible"
    try:
        stale = git("merge-base", main, pr["head"]["sha"]) != main
    except subprocess.SubprocessError:
        return "history unavailable"
    if not stale and settled(pr["head"]["sha"]):
        return "nothing to recheck"
    found = evidence(pr, repo)
    if found == NONE and not stale and may_update and len(lineage(pr["head"]["sha"])) > 1:
        # An earlier sweep updated this branch but could not start its checks.
        return "updated" if start(number, repo, main) else "checks not started"
    if isinstance(found, str):
        return found
    report, record, run = found
    if stale:
        if pr["mergeable"] is None:
            # GitHub computes this after main moves. The next sweep sees the answer.
            return UNKNOWN
        if pr["mergeable"]:
            return update(pr, repo, main) if may_update else TURN
        merge = join(pr["head"]["sha"], main)
        if not merge:
            return "conflicts with main"
        return update(pr, repo, main, merge) if may_update else TURN
    try:
        # Decide before writing, so waiting PRs do not collect failed statuses.
        live = current(record, repo)
        protected = inspect_tree(record, report["contract"]) is True
    except ValueError as reason:
        return str(reason)
    if protected and not owner_approved(live, record):
        return ask(live, repo)
    enforce(report, record, run, repo, "merge" if api("")["allow_auto_merge"] else "check")
    return "accepted"


def finished(run):
    """The run that asked for this sweep is still closing when the sweep starts."""
    for _ in range(12):
        if api(f"/actions/runs/{run}")["status"] == "completed":
            return
        time.sleep(5)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repo = os.environ["GITHUB_REPOSITORY"]
    tip = git("rev-parse", "HEAD")
    # An approval names one PR. Its failure must be visible.
    inputs = event.get("inputs") or {}
    one = inputs.get("pr")
    if inputs.get("run"):
        finished(int(inputs["run"]))
    if one:
        numbers = [int(one)]
    else:
        numbers = sorted(pr["number"] for pr in api("/pulls?state=open&base=main&per_page=100"))
    failed = busy = False
    for number in numbers:
        try:
            result = recheck(number, repo, tip, may_update=not busy and not one)
            if one and result in (TURN, UNKNOWN):
                # Only the sweep holds the owner's token for branch updates.
                dispatch(repo, SWEEP, dict(ref="main"))
            # Updating several branches at once wastes runs: the first merge
            # makes the others stale again.
            busy = busy or result in ("accepted", "updated", "checks are running")
        except (subprocess.SubprocessError, KeyError, ValueError, TypeError) as error:
            # One malformed PR must not stop the others.
            reason = (getattr(error, "stderr", None) or b"").decode(errors="replace").strip()
            result, failed = f"{type(error).__name__} {reason[-300:]}".strip(), True
        print(f"PR #{number}: {result}")
    # Expired evidence on an old PR must not turn every scheduled sweep red.
    if failed and one:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
