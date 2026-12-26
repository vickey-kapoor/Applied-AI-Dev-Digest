"""Find an outcome that was recorded today but has not reached main.

The publisher pushes each day's record to a digest-stage branch before it
verifies it. If verification or the push to main then fails, main still says
today has not run. Without this check every later run would repeat the paid
ranking for a day that already has an outcome.

Standard library only: it runs before dependencies are installed.
"""

import json
import subprocess
import sys

from src.schedule_guard import now_local


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True)


def staged_for(day: str) -> str | None:
    """Return the staging branch holding `day`'s outcome, if there is one.

    Any git or parsing failure propagates, so an unreadable record stops the
    run instead of reading as "nothing happened today".
    """
    for line in _git("ls-remote", "origin", "refs/heads/digest-stage/*").splitlines():
        sha, ref = line.split("\t")
        _git("fetch", "--quiet", "--depth=1", "origin", sha)
        state = json.loads(_git("show", f"{sha}:data/schedule_state.json"))
        if state.get("last_daily_date") == day:
            return ref.removeprefix("refs/heads/")
    return None


def main() -> int:
    branch = staged_for(now_local().date().isoformat())
    if branch:
        print(
            f"::warning::Today's outcome is on {branch} but not on main. "
            "Not running again. See Recovering a staged record in docs/OPERATIONS.md.",
            file=sys.stderr,
        )
    print("true" if branch else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
