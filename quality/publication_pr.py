"""Open the staged data PR from a clean, trusted main checkout. Never merge."""

import json
import os
import re
import subprocess
import time

from measure import git
from publication import inspect_record
from recheck import dispatch
from report import api


def request(repo, branch, day):
    """Reuse the original PR after partial failure, even if it has since closed."""
    owner = repo.split("/")[0]
    found = api(f"/pulls?state=all&base=main&head={owner}:{branch}")
    if found:
        (pr,) = found
        return pr["number"]
    body = dict(
        head=branch,
        base="main",
        title=f"Record daily digest outcome for {day}",
        body="Generated ledger and schedule only. Review the staged receipt and both required checks. Never resend to repair publication.",
    )
    result = subprocess.run(
        ["gh", "api", "--input", "-", f"repos/{repo}/pulls"],
        input=json.dumps(body).encode(),
        capture_output=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)["number"]


def integration(number, repo, branch, base, head):
    for _ in range(12):
        pr = api(f"/pulls/{number}")
        if (
            pr["base"]["ref"] != "main"
            or pr["base"]["repo"]["full_name"] != repo
            or pr["head"]["repo"]["full_name"] != repo
            or pr["head"]["ref"] != branch
            or pr["head"]["sha"] != head
        ):
            raise ValueError("Unexpected publication PR")
        if pr["merged"]:
            return None
        if pr["state"] != "open" or pr["draft"] or pr["base"]["sha"] != base:
            raise ValueError("Closed, draft or stale publication PR")
        if pr["mergeable"] is True and pr["merge_commit_sha"]:
            merge = pr["merge_commit_sha"]
            commit = api("/git/commits/" + merge)
            parents = [p["sha"] for p in commit["parents"]]
            if parents == [base, head] and commit["tree"]["sha"] == git(
                "rev-parse", head + "^{tree}"
            ):
                return merge
            raise ValueError("Unexpected publication merge")
        time.sleep(5)
    raise ValueError("No verified merge for staged record")


def already_running(rows, branch, number, base, head):
    """Only the newest exact PR run can spare a dispatch."""
    matches = [r for r in rows if r["head_branch"] == branch and r["head_sha"] == head]
    if not matches:
        return False
    row = max(matches, key=lambda r: (r["id"], r["run_attempt"]))
    if (
        row["status"] not in ("queued", "in_progress")
        and row["conclusion"] != "success"
    ):
        return False
    return row["event"] in ("pull_request", "workflow_dispatch") and any(
        pr["number"] == number
        and pr["base"]["sha"] == base
        and pr["head"]["sha"] == head
        for pr in row["pull_requests"]
    )


def publish(repo, run, head):
    if not re.fullmatch(r"[1-9][0-9]*", run) or not re.fullmatch("[0-9a-f]{40}", head):
        raise ValueError("Invalid publication identity")
    branch = f"digest-stage/{run}-{head}"
    base = git("rev-parse", "HEAD")
    if git("rev-parse", f"refs/remotes/origin/{branch}") != head:
        raise ValueError("Staging branch moved")
    parent = git("rev-parse", head + "^")
    day = inspect_record(parent, head, run)
    url = f"https://github.com/{repo}"
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(
            f"Staged {day} at `{head}`. If Actions cannot open a PR, "
            f"[review this branch]({url}/compare/main...{branch}) and open it manually. Never resend.",
            file=summary,
            flush=True,
        )
        if parent != base:
            print(
                "Main advanced. Reconcile the receipt in a fresh data-only PR from current main. "
                "Keep all later records and never roll back the schedule.",
                file=summary,
            )
            raise ValueError("Main moved since staging")
        if api(f"/git/ref/heads/{branch}")["object"]["sha"] != head:
            raise ValueError("Staging branch moved before publication")
        number = request(repo, branch, day)
        print(
            f"[Publication PR #{number}]({url}/pull/{number}). "
            "If checks do not start, retry only this publication job. "
            "If main moves, preserve later entries and reconcile the receipt on current main.",
            file=summary,
        )
    merge = integration(number, repo, branch, base, head)
    if merge is None:
        return
    # The Actions token may suppress pull_request events. Ask for the same
    # independent checks the trusted branch updater starts, never a status.
    inputs = dict(pr=str(number), base=base, candidate=merge)
    for name, body in (("ci.yml", {}), ("quality.yml", dict(inputs=inputs))):
        runs = api(f"/actions/workflows/{name}/runs?head_sha={head}&per_page=100")
        if already_running(runs["workflow_runs"], branch, number, base, head):
            continue
        if api(f"/git/ref/heads/{branch}")["object"]["sha"] != head:
            raise ValueError("Staging branch moved before dispatch")
        dispatch(repo, name, dict(body, ref=branch))


if __name__ == "__main__":
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Publishing requires main")
    publish(
        os.environ["GITHUB_REPOSITORY"],
        os.environ["GITHUB_RUN_ID"],
        os.environ["STAGED_SHA"],
    )
