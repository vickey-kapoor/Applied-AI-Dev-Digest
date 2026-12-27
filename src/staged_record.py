"""Find an outcome awaiting publication on main.

The publisher pushes each day's record to a digest-stage branch before it
verifies it. If verification or PR creation fails, main still says
today has not run. Without this check every later run would repeat the paid
ranking for a day that already has an outcome.

Standard library only: it runs before dependencies are installed.
"""

import json
from datetime import date
import subprocess
import sys

from src.schedule_guard import now_local


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True)


def staged_for(day: str) -> str | None:
    """Identify an unpublished day before any ranking or delivery.

    Any git or parsing failure propagates, so an unreadable record stops the
    run instead of reading as "nothing happened today".
    """
    published = json.loads(_git("show", "HEAD:data/schedule_state.json"))
    last = date.fromisoformat(published["last_daily_date"]) if published else None
    today = date.fromisoformat(day)
    if last and last > today:
        raise ValueError("Main already records a later day")
    # A full checkout usually already has these objects. Fetch any stage
    # created since checkout, without switching to the untrusted branch.
    local = set(
        _git(
            "for-each-ref",
            "--format=%(objectname)",
            "refs/remotes/origin/digest-stage/",
        ).splitlines()
    )
    for line in _git("ls-remote", "origin", "refs/heads/digest-stage/*").splitlines():
        sha, ref = line.split("\t")
        if sha not in local:
            _git("fetch", "--quiet", "origin", sha)
        state = json.loads(_git("show", f"{sha}:data/schedule_state.json"))
        staged = date.fromisoformat(state["last_daily_date"])
        # A prior day awaiting review can still contain today's top pick.
        # Published stages can remain on the remote after the PR merges.
        if last == staged == today:
            # A forced retry after a reviewed abstention remains possible.
            records = json.loads(_git("show", "HEAD:data/digests.json"))["digests"]
            run = ref.rsplit("/", 1)[1].split("-", 1)[0]
            if any(r.get("workflow_run_id") == run for r in records):
                continue
        # An empty bootstrap has no accepted date. A publisher always writes
        # both fields. An older date alone is not a publication receipt.
        if staged == today or (staged > last if last else state.get("last_daily_at")):
            return ref.removeprefix("refs/heads/")
    return None


def main() -> int:
    branch = staged_for(now_local().date().isoformat())
    if branch:
        print(
            f"::warning::An outcome is on {branch} but not on main. "
            "Not running again. See Recovering a staged record in docs/OPERATIONS.md.",
            file=sys.stderr,
        )
    print("true" if branch else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
