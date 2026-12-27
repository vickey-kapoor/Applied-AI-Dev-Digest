"""Stage a validated daily record before requesting a reviewed data PR.

`publication.py gate` runs the same application suite on the checked-out
revision before anything is spent or sent. Without an argument it verifies the
generated data commit afterwards.
"""

import json
import os
from datetime import datetime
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
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GH_", "GITHUB_", "ACTIONS_"))
        }
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=tmp, env=env, check=True
        )


def gate():
    # A run that could not publish its record must not send.
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Publishing requires main")
    run_suite(git("rev-parse", "HEAD"))


def inspect_record(base, sha, run, *, staging=False):
    """Verify a single data commit, without ever checking out its contents."""
    if git("show", "-s", "--format=%P", sha) != base:
        raise ValueError("Expected one child of the fetched main branch")
    paths = git("diff", "--name-only", "--no-renames", "-z", base, sha).split("\0")[:-1]
    if set(paths) != DATA:
        raise ValueError("Expected exactly the daily ledger and schedule")
    for revision in (base, sha):
        for path in DATA:
            if not git("ls-tree", revision, "--", path).startswith("100644 blob "):
                raise ValueError("Missing or unsafe data file")
    digests = json.loads(git("show", sha + ":data/digests.json"))
    state = json.loads(git("show", sha + ":data/schedule_state.json"))
    validate(paths, digests, state, run)
    if staging:
        return  # Preserve a scoped receipt even if its reconciliation fails.
    day = state["last_daily_date"]
    (receipt,) = [r for r in digests["digests"] if r.get("workflow_run_id") == run]
    when = datetime.fromisoformat(state["last_daily_at"])
    if (
        when.tzinfo is None
        or when.date().isoformat() != day
        or receipt.get("local_date") != day
    ):
        raise ValueError("Receipt and schedule must identify the same local day")
    previous = json.loads(git("show", base + ":data/schedule_state.json"))
    if previous.get("last_daily_date", "") > day:
        raise ValueError("Cannot roll back the schedule")
    expected = dict(previous, last_daily_date=day, last_daily_at=state["last_daily_at"])
    if state != expected:
        raise ValueError("Unrelated schedule edits")
    # Match the exporter's one-day replacement and bounded retention rule.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from src.constants import DIGEST_CAP_DAYS
    finally:
        sys.path.pop(0)

    before = json.loads(git("show", base + ":data/digests.json"))
    rows = before["digests"]
    same_day = [r for r in rows if (r.get("local_date") or r.get("date")) == day]
    if same_day:
        (old,) = same_day
        if old.get("telegram_sent") or old.get("delivery_status") in (
            "delivered",
            "ambiguous_delivery",
        ):
            raise ValueError("Cannot replace a terminal delivery")
        updated = [receipt if r is old else r for r in rows]
    else:
        updated = [receipt, *rows][:DIGEST_CAP_DAYS]
    if digests != dict(before, digests=updated):
        raise ValueError("Unrelated ledger edits")
    return day


def main():
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Publishing requires main")
    sha = git("rev-parse", "HEAD")
    run = os.environ["GITHUB_RUN_ID"]
    inspect_record(git("rev-parse", "origin/main"), sha, run, staging=True)
    # The message may already be sent. Preserve the validated receipt before
    # the post-send suite, any rebase, and any attempt to open its PR.
    stage = f"digest-stage/{run}-{sha}"
    subprocess.run(["git", "push", "origin", f"{sha}:refs/heads/{stage}"], check=True)
    print(
        f"Record staged on {stage}. Recover it there if checks fail. Never resend.",
        flush=True,
    )
    run_suite(sha)


if __name__ == "__main__":
    if sys.argv[1:] == ["gate"]:
        gate()
    elif sys.argv[1:]:
        raise SystemExit("usage: publication.py [gate]")
    else:
        main()
