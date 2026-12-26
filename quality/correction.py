"""One reviewed calendar repair. Accept no PR-provided paths, commands or pins."""

import hashlib
import json
import subprocess
import xml.etree.ElementTree as ET

PR = 142
CLOCK = "tests/test_shadow_live_review.py"
WATCHDOG = "tests/test_cloud_operator.py"
CASE = "tests.test_shadow_live_review::test_guards_window_stale_ledger_and_redacted_cli"
CONTROL = "tests.test_cloud_operator::test_watchdog"
# Git raw diff of 42df7e6..9f5246c, including the two regression records.
# The second form is the exact same patch after the clock fixture has landed.
BOTH = "b66a177db7f672f83697ec28616ed386c1deeb546ff0ace6fb27f0ab651e854c"
REMAINING = "5750e57fdad85418c163dfdfd699c94a1d76909bec07a3d16487d1631fbc954d"
BEFORE = {
    CLOCK: "485aa101380f785e3cb0f304f8e32eb5fbdcdea49591c5abb5639f7da9a60a4e",
    WATCHDOG: "fbf73e08ebf66e24dec198eb95b0b51d5e3bb3e5761741e9c10ae97f54a890f8",
    "quality/lessons.json": "33ea7caed29a4668e3b6b650b8c7a34e30966320588b9f9dbe8db49a7afb3a20",
}
AFTER = {
    CLOCK: "5c84bbe0ddd2ad7c0d405e4d62fd87a5bf6bb3788e3e2002c6e39c12a6baf3f1",
    WATCHDOG: "40968399948106946dc6e07923f9588ea85737ef7b035af2672c582aeace603e",
    "quality/lessons.json": "cf6af03c4a4299e8520a6147f8d6879725a369d92d603281c81a288997e19136",
}


def original(pin):
    if pin == BOTH:
        return BEFORE
    if pin == REMAINING:
        return {**BEFORE, CLOCK: AFTER[CLOCK]}
    raise ValueError("Unknown calendar correction")


def match(base, revision):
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
    pin = hashlib.sha256(raw).hexdigest()
    if pin not in (BOTH, REMAINING):
        return None
    for ref, files in ((base, original(pin)), (revision, AFTER)):
        for path, expected in files.items():
            blob = subprocess.check_output(["git", "cat-file", "blob", f"{ref}:{path}"])
            if hashlib.sha256(blob).hexdigest() != expected:
                return None
    return pin


def clock_failure(xml):
    for node in ET.parse(xml).iter("testcase"):
        if node.get("classname") + "::" + node.get("name") == CASE:
            failure = node.find("failure")
            message = failure.get("message", "") if failure is not None else ""
            return (
                message.startswith("AssertionError: assert 0 == 1\n")
                and "<module 'src.shadow_live_review'" in message
                and message.rstrip().endswith(".main")
            )
    return False


def verified(side, pin):
    """A complete fresh measurement must improve only the expected outcome."""
    old = side["cases"]
    new = side["calendar_replay"]
    expected = {CASE: "failure"} if pin == BOTH else {}
    stable = (
        "revision",
        "base",
        "candidate",
        "python",
        "platform",
        "packages",
        "evaluation",
        "static",
    )
    return (
        all(side[k] == new[k] for k in stable)
        and side["pytest_exit"] == len(expected)
        and side["policy_exit"] == new["policy_exit"] == 0
        and side["eval_exit"] == new["eval_exit"] == 0
        and side["clock_failure"] is bool(expected)
        and old.get(CONTROL) == "passed"
        and CASE in old
        and {k: v for k, v in old.items() if v != "passed"} == expected
        and new["pytest_exit"] == 0
        and new["cases"] == dict.fromkeys(old, "passed")
        and new["coverage"] >= side["coverage"]
        and all(side["inputs"][p] == original(pin)[p] for p in (CLOCK, WATCHDOG))
        and new["inputs"]
        == {**side["inputs"], CLOCK: AFTER[CLOCK], WATCHDOG: AFTER[WATCHDOG]}
    )


def pair(base, candidate, number, head, a, b):
    """Leave frozen measurements intact. Never promote partial or unrelated results."""
    if number != PR:
        return None
    pin = match(base, candidate)
    if not (
        pin
        and match(base, head) == pin
        and a["base"] == b["base"] == base
        and a["candidate"] == b["candidate"] == candidate
        and a["revision"] == base
        and b["revision"] == candidate
        and a["cases"] == b["cases"]
        and verified(a, pin)
        and verified(b, pin)
    ):
        raise ValueError("Incomplete or unexpected calendar correction")
    return pin


def check_bundle(report, bundle):
    """Validate both raw measurements again without checkout or execution."""
    if report["pr"] != PR and "calendar_correction" not in report:
        return
    pin = report["calendar_correction"]
    original(pin)
    if report["pr"] != PR:
        raise ValueError("Unexpected calendar report")
    measurements = []
    for name in ("base", "candidate"):
        filename = name + ".json"
        (info,) = [f for f in bundle.infolist() if f.filename == filename]
        if info.file_size > 5_000_000:
            raise ValueError("Oversize calendar measurement")
        raw = bundle.read(info)
        if hashlib.sha256(raw).hexdigest() != report["inputs"][filename]:
            raise ValueError("Calendar digest mismatch")
        side = json.loads(raw)
        if not (
            side["revision"] == report[name]
            and side["base"] == report["base"]
            and side["candidate"] == report["candidate"]
            and verified(side, pin)
        ):
            raise ValueError("Invalid archived replay")
        measurements.append(side)
    a, b = measurements
    if any(a[k] != b[k] for k in ("cases", "inputs", "python", "packages")):
        raise ValueError("Mismatched archived measurements")
