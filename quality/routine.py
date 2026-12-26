"""Shared path and evidence checks for the reporter and the trusted controller."""

import json
import re
from fnmatch import fnmatchcase

from history import fingerprint

LEDGER = "quality/lessons.json"
DOC = re.compile(r"README\.md|docs/(?:[\w-]+/)*[\w-]+\.md")
TEST = re.compile(r"tests/test_[a-z0-9_]+\.py")
# Application logic and source adapters. Infrastructure, paid clients, live
# entry points, security boundaries and unknown areas stay owner-controlled.
CODE = re.compile(
    r"src/(?:ai_text|article_fetcher|editorial_scope|editorial_selection|fetcher|"
    r"grounding|quantities|topic_config|prepared_brief|"
    r"(?:features|fetchers|editorial|parsing|ranking|selection|formatting|utils)/"
    r"(?:[a-z][a-z0-9_]*/)*[a-z][a-z0-9_]*)\.py"
)
SENSITIVE = re.compile(
    r"(?:^|[/_])(?:admin|auth|authentication|billing|budgets?|credentials?|delivery|deploy|infra|kv|"
    r"clients?|cloud|costs?|github|keys?|live|migrations?|models?|oauth|paid|payments?|permissions?|"
    r"production|publish|redis|secrets?|security|send|spend|telegram|tokens?|workflows?)"
    r"(?:[/_.]|$)"
)


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate lesson field")
    return result


def additions(paths, base, head, number, git):
    """Only append well-formed records for this PR. Never trust the report alone."""
    if LEDGER not in paths or number < 1:
        return []
    before, after = [
        json.loads(git("show", f"{ref}:{LEDGER}"), object_pairs_hook=unique)
        for ref in (base, head)
    ]
    if not (isinstance(before, list) and before and isinstance(after, list)):
        return []
    if json.dumps(after[: len(before)], sort_keys=True) != json.dumps(
        before, sort_keys=True
    ):
        return []
    new = after[len(before) :]
    seen = {row["id"] for row in before}
    for row in new:
        if not (
            isinstance(row, dict)
            and set(row)
            == {
                "id",
                "pr",
                "area",
                "requirement",
                "failed",
                "corrected",
                "observation",
                "invariant",
                "test",
            }
            and type(row["pr"]) is int
            and row["pr"] == number
            and all(
                isinstance(v, str) and v.strip() and len(v) <= 1000
                for k, v in row.items()
                if k != "pr"
            )
            and re.fullmatch(r"[a-z0-9_-]+", row["id"])
            and row["id"] not in seen
            and row["area"] in {"grounding", "selection", "delivery", "governance"}
            and re.fullmatch(r"test_[a-zA-Z0-9_]+", row["test"])
            and all(
                re.fullmatch(r"[0-9a-f]{40}", row[k]) for k in ("failed", "corrected")
            )
            and row["failed"] != row["corrected"]
        ):
            return []
        seen.add(row["id"])
    return new


def routine(paths, contract, touched=(), *, added=(), protected=(), fixed=()):
    paths = set(paths)
    changed = set(touched)
    if contract is not None:
        form = contract["path"]
        if (
            form not in paths
            or not re.fullmatch(r"quality/contracts/[a-z0-9_-]+\.json", form)
            or contract["kind"] not in {"docs", "feature", "fix"}
        ):
            return False
        paths.remove(form)
        source = any(CODE.fullmatch(p) for p in paths)
        if (
            (source and contract["kind"] == "docs")
            or (not source and contract["kind"] != "docs")
            or (contract["kind"] == "fix" and not added)
        ):
            return False
    if added:
        # The archive retains SHA-256 fingerprints of red-to-green case IDs.
        # A different new file or a preexisting passing case cannot qualify.
        modules = [p[:-3].replace("/", ".") for p in paths if TEST.fullmatch(p)]
        if any(
            not any(
                fingerprint(f"{module}::{row['test']}") in fixed for module in modules
            )
            for row in added
        ):
            return False
        paths.discard(LEDGER)
        changed.discard(LEDGER)
    return (
        bool(paths)
        and not changed
        and all(
            (
                DOC.fullmatch(p)
                or TEST.fullmatch(p)
                or (CODE.fullmatch(p) and not SENSITIVE.search(p))
            )
            and p != "tests/test_quality_memory.py"
            and not any(fnmatchcase(p, pattern) for pattern in protected)
            for p in paths
        )
    )
