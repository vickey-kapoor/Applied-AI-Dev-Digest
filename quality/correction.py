"""One reviewed clock correction. No PR-supplied selectors or commands."""

import hashlib
import subprocess
import xml.etree.ElementTree as ET

# Raw diff of 42df7e6..acb51e8, including before/after blobs, modes and paths.
PATCH = "0af4c10ee6fcdcd8872e11ac845850e9ec2107de7fa26ac879ffe16c39b33cf4"
FILE = "tests/test_shadow_live_review.py"
CASE = "tests.test_shadow_live_review::test_guards_window_stale_ledger_and_redacted_cli"


def matches(base, revision):
    raw = subprocess.check_output(
        [
            "git",
            "diff-tree",
            "--no-commit-id",
            "--no-renames",
            "--raw",
            "--no-abbrev",
            "-r",
            "-z",
            base,
            revision,
        ]
    )
    return hashlib.sha256(raw).hexdigest() == PATCH


def clock_failure(xml):
    for node in ET.parse(xml).iter("testcase"):
        if node.get("classname") + "::" + node.get("name") == CASE:
            message = node.find("failure").get("message", "")
            return (
                message.startswith("AssertionError: assert 0 == 1\n")
                and "<module 'src.shadow_live_review'" in message
                and message.rstrip().endswith(".main")
            )
    return False


def verified(side):
    """Require the complete corrected application suite with identical case IDs."""
    old = side["cases"]
    replay = side.get("clock_replay", {})
    expected = {k: "passed" for k in old if not k.startswith("governance.")}
    return (
        side["pytest_exit"] == 1
        and side["policy_exit"] == 0
        and {k: v for k, v in old.items() if v != "passed"} == {CASE: "failure"}
        and replay.get("signature") is True
        and replay.get("exit") == 0
        and replay.get("cases") == expected
    )


def approved(api, number, head):
    """Only a live, owner-applied label for this exact head counts."""
    issue = api(f"/issues/{number}")
    label = "baseline-" + head
    if label not in {row["name"] for row in issue["labels"]}:
        return False
    events = api(f"/issues/{number}/events?per_page=100")
    if len(events) >= 100:
        return False
    owner = api("")["owner"]
    for event in reversed(events):
        if (
            event["event"] in ("labeled", "unlabeled")
            and event["label"]["name"] == label
        ):
            actor = event.get("actor") or {}
            return (
                event["event"] == "labeled"
                and owner["type"] == "User"
                and actor.get("id") == owner["id"]
                and actor.get("type") == "User"
            )
    return False


def select(base, candidate, number, head, a, b, api):
    """Preserve the raw artifacts. Use actual rerun outcomes only for this pair."""
    if not (
        number
        and verified(a)
        and verified(b)
        and matches(base, candidate)
        and approved(api, number, head)
    ):
        return a, b

    def corrected(side):
        replay = side["clock_replay"]
        return dict(
            side, pytest_exit=replay["exit"], cases={**side["cases"], **replay["cases"]}
        )

    return corrected(a), corrected(b)
