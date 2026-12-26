"""Verify a generated data commit before a protected main push.

`publication.py gate` runs the same application suite on the checked-out
revision before anything is spent or sent. Without an argument it verifies the
generated data commit afterwards.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from measure import git, snapshot

DATA = {"data/digests.json", "data/schedule_state.json"}


def validate(paths, digests, state, run):
    if not paths or not set(paths) <= DATA:
        raise ValueError("Only generated digest data can be published")
    if "data/digests.json" in paths:
        matches = [d for d in digests["digests"] if d.get("workflow_run_id") == run]
        if len(matches) != 1 or type(matches[0].get("telegram_sent")) is not bool:
            raise ValueError("Expected one delivery or abstention record from this run")
    if not state.get("last_daily_date") or not state.get("last_daily_at"):
        raise ValueError("Missing schedule state")


def run_suite(sha):
    with tempfile.TemporaryDirectory() as tmp:
        snapshot(Path(tmp), sha)
        # Application tests deliberately exercise failure summaries. Keep those
        # diagnostics and runner command files outside the delivery workflow.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GH_", "GITHUB_", "ACTIONS_"))}
        subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=tmp, env=env, check=True)


def gate():
    # A run that could not publish its record must not send.
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Publishing requires main")
    run_suite(git("rev-parse", "HEAD"))


def main():
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Publishing requires main")
    sha = git("rev-parse", "HEAD")
    base = git("rev-parse", "origin/main")
    if sha == base:
        return
    if git("show", "-s", "--format=%P", sha) != base:
        raise ValueError("Expected one child of the fetched main branch")
    paths = git("diff", "--name-only", "--no-renames", "-z", base, sha).split("\0")[:-1]
    for path in DATA:
        if not git("ls-tree", sha, "--", path).startswith("100644 blob "):
            raise ValueError("Missing or unsafe data file")
    run = os.environ["GITHUB_RUN_ID"]
    validate(paths, json.loads(git("show", sha + ":data/digests.json")),
             json.loads(git("show", sha + ":data/schedule_state.json")), run)
    # The message may already be sent, so keep the validated record on the remote
    # before running anything that can fail. GitHub also needs the object before
    # it can associate results with its SHA. Main still requires both statuses.
    stage = f"digest-stage/{run}-{sha}"
    subprocess.run(["git", "push", "origin", f"{sha}:refs/heads/{stage}"], check=True)
    print(f"Record staged on {stage}. If this step fails, recover it from there. "
          "Never resend.", flush=True)
    run_suite(sha)
    repo = os.environ["GITHUB_REPOSITORY"]
    url = f"https://github.com/{repo}/actions/runs/{run}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}"
    for context, result in [("Python tests", "Application tests passed on generated data revision"),
                            ("verified-quality", "Validated daily data scope, receipt and schedule")]:
        subprocess.run(["gh", "api", f"repos/{repo}/statuses/{sha}", "-f", "state=success",
                        "-f", "context=" + context, "-f", "description=" + result,
                        "-f", "target_url=" + url], check=True, stdout=subprocess.DEVNULL)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"Daily publication verified on {sha} against {base}. Both checks passed.", file=summary)


if __name__ == "__main__":
    if sys.argv[1:] == ["gate"]:
        gate()
    elif sys.argv[1:]:
        raise SystemExit("usage: publication.py [gate]")
    else:
        main()
