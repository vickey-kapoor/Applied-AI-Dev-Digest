"""Validate a new regression against the complete frozen pytest case group."""

import re

from history import fingerprint
from routine import LEDGER, TEST, lessons_proven


def selected(cases, name):
    # A pytest parameter ID can itself contain "::". Only the first separator
    # divides the exact module/class owner from the function and its parameters.
    def matches(key):
        leaf = key.partition("::")[2]
        return leaf == name or (leaf.startswith(name + "[") and leaf.endswith("]"))

    return {key: status for key, status in cases.items() if matches(key)}


def lesson_issue(paths, touched, added, before, after):
    """Return a safe diagnostic. Never copy PR text or case IDs into Markdown."""
    if LEDGER not in paths:
        return None
    if not added:
        return (
            "Keep existing lessons in order and append only valid records for this PR."
        )

    for index, row in enumerate(added, 1):
        if row["area"] == "governance":
            # Governance cases run on their own revision. replay() still checks them.
            continue
        label = f"New lesson {index} · "
        name = row["test"]
        old = selected(before["cases"], name)
        new = selected(after["cases"], name)
        if not old or old.keys() != new.keys():
            return label + "The named test needs identical case IDs on both revisions."
        owners = {key.partition("::")[0] for key in old}
        if len(owners) != 1:
            return label + "The test name must identify one module and class."
        files = {
            side.get("case_files", {}).get(key)
            for key in old
            for side in (before, after)
        }
        if len(files) != 1 or None in files:
            return label + "The test source is missing or changed between revisions."
        (path,) = files
        if (
            not isinstance(path, str)
            or not TEST.fullmatch(path)
            or path in touched
            or path not in paths
            or path not in before["inputs"]
            or before["inputs"][path] != after["inputs"].get(path)
        ):
            return (
                label
                + "Use a new standalone test module with identical frozen contents."
            )
        module = path.removesuffix(".py").replace("/", ".")
        (owner,) = owners
        if not re.fullmatch(re.escape(module) + r"(?:\.[A-Za-z_]\w*)*", owner):
            return label + "The collected test does not belong to its source module."

        # Retain full case hashes in receipts. A missing import, setup failure or
        # collection error cannot stand in for an assertion about behavior.
        failures = {key for key, state in old.items() if state == "failure"}
        if (
            not failures
            or not failures.issubset(before.get("assertion_failures", ()))
            or set(old.values()) - {"passed", "failure"}
            or set(new.values()) != {"passed"}
        ):
            return (
                label
                + "Require a failing assertion on the base and all cases passing on the candidate."
            )
        if not lessons_proven(
            paths,
            touched,
            [row],
            {fingerprint(key) for key in failures},
            matched={(module, name): old.keys()},
        ):
            return label + "Place the regression in a new standalone test module."
    return None
