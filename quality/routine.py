"""Shared cost, lesson and test-retention checks for the reporter and the controller."""

import json
import re

from history import fingerprint
from pins import bump, bumps_only, changes, workflow

LEDGER = "quality/lessons.json"
NAMED = re.compile(r"\s*(?:async )?def (test_\w+)\(")
TEST = re.compile(r"tests/(?:[a-zA-Z_]\w*/)*test_[a-zA-Z0-9_]+\.py")
SPEND = re.compile(
    r"\bOPENAI_(?!CHANGELOG)|LIVE_OPENAI|ANTHROPIC_API|API_KEY|\b(?:OpenAI|Anthropic)\(|\b(?:call_json|summarize_release|rank_\w+)\(|"
    r"api\.(?:openai|anthropic)\.com|chat\.completions|max_(?:output_|completion_)?tokens|"
    r"reasoning_effort|\bgpt-\d|BUDGET|ATTEMPTS\b|model_budget|sanitize_prompt_text|DIGEST_MAX_RESULTS|MAX_LIVE_|max_retries|model-budget|(?i:flush(?:db|all))|"
    r"max_budget_usd|confirm.paid|"
    # The morning digest's candidate limit and meter.
    r"(?i:assessment_limit)|require_budget|\bModelBudget\("
)
# In files that build a paid request, any size is spending: a named limit, a
# slice, or a bare number of two or more digits.
# A call may be split over lines, so one part of it is enough.
MODEL_CALL = r"call_json|completions"
SIZE = re.compile(r"\s*_?[A-Z][A-Z0-9_]*\s*(?::[^=]+)?=.*\d|.*\[\s*:\s*\w+\s*\]|.*(?<![\w.])\d[\d_]+\b")
# How many candidates reach the paid ranking prompt, and from how far back.
# Download and paging limits do not change the prompt.
POOL_FILES = ("src/constants.py", "src/fetcher.py", "src/fetchers/", "main.py")
POOL = re.compile(
    r"\s*_?(?!TELEGRAM_|\w*(?:BYTES|PAGES?)\b)(?:[A-Z0-9]+_)*(?:MAX|MIN|LIMIT|CAP|PER|COUNT)(?:_[A-Z0-9]+)*\s*(?::[^=]+)?=(?!=)|"
    r".*getenv\(\s*[\"'](?!TELEGRAM_)(?:[A-Z0-9]+_)*(?:MAX|MIN|LIMIT|CAP|PER|COUNT)(?:_[A-Z0-9]+)*[\"']|"
    r".*\b(?:max|min)_(?:results|items|candidates|age_hours)\s*(?::\s*int\s*)?=\s*\d"
)
# The same limits as environment settings in a workflow that holds a paid key.
POOL_SETTING = re.compile(r"\b(?!TELEGRAM_)(?:[A-Z0-9]+_)*(?:MAX|MIN|LIMIT|CAP|PER|COUNT)(?:_[A-Z0-9]+)*\b[\"']?\s*[:=]")
# The meter keeps its record in this database. Another one starts again from zero.
STORE = re.compile(r"KV_REST_API")
STORE_USE = re.compile(r"\bKV_REST_API")
# Standard hosted runners are free for this public repository.
RUNNER = re.compile(r"\s*runs-on:(?!\s*ubuntu-latest\s*$)")
# What lets a workflow act as the owner or publish the merge decision itself.
APPROVER = re.compile(r"MERGE_TOKEN|\bas_owner\b|merge-automation|cost-approval|\bstatuses\b|write-all|"
                      r"\bchecks[\"']?\s*:|\benvironment[\"']?\s*:(?!\s*digest-[\w-]+\s*$)")
# Files that decide what may merge. The owner hears about each change.
RULES = re.compile(
    r"quality/(?!contracts/|lessons\.json$|(?:test_)?publication(?:_pr)?\.py$|.*\.md$).+|pytest\.ini|src/owner_alert\.py|"
    r"\.github/workflows/(?:ci|quality|archive-quality|recheck-quality|approve-cost|review-finished|owner-alert)\.yml"
)
SCHEDULE = re.compile(r"\bcron:|\bschedule:|\bmatrix:|repository_dispatch|workflow_run|"
                      # Starting another workflow may start a paid one.
                      r"\bworkflow run\b|/dispatches\b|\bactions:\s*write|write-all")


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


def costs(diff, files, paid=(), models=()):
    """Why a change may alter spending. Only these need the owner.

    `files` decide what counts as cost, so they cannot vouch for themselves.
    `paid` are workflows that hold a paid key, where timing also matters.
    `models` are modules that build paid requests, where sizes also matter.
    """
    reasons = set()
    pins = {}
    for path, sign, text in changes(diff):
        if path in files and bump(path, text):
            pins.setdefault(path, {"+": [], "-": []})[sign].append(bump(path, text))
    # Another dependency in an owner's file is not a version bump.
    swapped = {path for path, names in pins.items() if sorted(names["+"]) != sorted(names["-"])}
    for path, _, text in changes(diff):
        if bump(path, text) and path not in swapped or text.lstrip().startswith("#"):
            continue
        if path in files:
            reasons.add(f"{path}: cost controls")
        elif (workflow(path) or path.startswith("quality/") and path.endswith(".py")
              and not path.startswith("quality/test_")) and APPROVER.search(text):
            reasons.add(f"{path}: who can approve")
        elif workflow(path) and (SPEND.search(text) or RUNNER.match(text)
                                 or path in paid and (SCHEDULE.search(text) or POOL_SETTING.search(text)
                                                    or STORE.search(text))):
            reasons.add(f"{path}: paid key, runner or schedule")
        elif path.endswith(".py") and path.startswith(("src/", "main.py", "preview.py", "evals/")) \
                and (SPEND.search(text) or STORE_USE.search(text) or path in models and SIZE.match(text)
                     or path.startswith(POOL_FILES) and POOL.match(text)):
            reasons.add(f"{path}: model use")
    return sorted(reasons)


def patch(base, head, git, *only):
    return git("-c", "core.quotePath=false", "diff", "--no-renames", "--no-ext-diff", "-U0", base, head, *only)


def flagged(base, head, files, git):
    """Every change that touches spending, whether or not the caps bound it."""
    from cost_equivalence import equivalent, paid_jobs_same
    from within_budget import meter_loosened

    diff = patch(base, head, git)
    paid, models = set(), set()
    for ref in (base, head):
        for path in git("ls-tree", "-r", "--name-only", ref, "--", ".github/workflows").splitlines():
            if "OPENAI_API_KEY" in git("show", f"{ref}:{path}"):
                paid.add(path)
        found = git("grep", "-lE", MODEL_CALL, ref, "--", "src", "main.py", "preview.py")
        models.update(line.removeprefix(ref + ":") for line in found.splitlines())
    # Beside a paid job, one that can neither use nor affect the key costs nothing.
    edited = {path for path, _, _ in changes(diff)}
    paid -= {path for path in paid & edited if paid_jobs_same(base, head, path, git)}
    reasons = [
        reason
        for reason in costs(diff, files, paid, models)
        if (path := reason.rpartition(": ")[0]) in files
        or not equivalent(base, head, path, git)
    ]
    if any(path.endswith(".py") and not path.startswith(("tests/", "quality/"))
           for path, _, _ in changes(diff)):
        reasons += meter_loosened(base, head, git)
    return reasons


def spending(base, head, files, git):
    """What the owner must approve. Read from git, never from the report.

    A change that provably stays under the caps in src/model_budget.py passes.
    """
    from within_budget import provable

    reasons = flagged(base, head, files, git)
    if not reasons or provable(reasons, patch(base, head, git), base, head, files, git):
        return []
    return reasons


def merge_rules(base, head, git):
    """Merge-rule files this changes. Version bumps of pinned tools do not count."""
    names = git("diff", "--no-renames", "--name-only", "-z", base, head).split("\0")
    return sorted(name for name in names if RULES.fullmatch(name)
                  and not bumps_only(patch(base, head, git, "--", name)))


def lessons_proven(paths, touched, added, fixed, *, matched=None):
    """New lessons need a new test that failed before. Old lessons never change."""
    if LEDGER not in paths:
        return True
    modules = [p[:-3].replace("/", ".") for p in paths if TEST.fullmatch(p) and p not in touched]

    def proven(module, name):
        keys = [f"{module}::{name}"] if matched is None else matched.get((module, name), ())
        return any(fingerprint(key) in fixed for key in keys)

    return bool(added) and all(
        row["area"] == "governance"  # Its own tests are not frozen. The replay still requires a pass.
        or any(proven(module, row["test"]) for module in modules)
        for row in added
    )


def tests_retained(diff, deleted):
    """Named tests may only go together with application code they covered.

    The frozen suite hides a removed test on its own PR. The next PR would
    freeze the smaller suite, so the loss has to be caught here.
    """
    if any(p.startswith("src/") and p.endswith(".py") for p in deleted):
        return True
    kept, lost = set(), set()
    for path, sign, text in changes(diff):
        match = path.startswith("tests/") and NAMED.match(text)
        if match:
            (kept if sign == "+" else lost).add((path, match[1]))
    return lost <= kept


def corpora_retained(base, head, git):
    """Evaluation cases may only be appended.

    Measurement restores the base corpora on both sides, so a lost or edited
    case would otherwise show no effect until it became the next baseline.
    """
    def files(ref):
        names = git("ls-tree", "-r", "--name-only", ref, "--", "evals").splitlines()
        return {p for p in names if p.endswith(".json")}

    def load(ref, path):
        return json.loads(git("show", f"{ref}:{path}"), object_pairs_hook=unique)

    def kept(before, after):
        return isinstance(after, dict) and all(
            isinstance(after.get(key), list) and after[key][:len(old)] == old
            for key, old in before.items() if isinstance(old, list)
        )

    old = files(base)
    return old <= files(head) and all(kept(load(base, p), load(head, p)) for p in old)
