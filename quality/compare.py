"""Compare measurements without importing candidate code. Decisions are advisory."""
from collections import Counter
import json
import os
import re

from lesson_proof import lesson_issue, selected
from measure import git, digest
from routine import additions, corpora_retained, flagged, merge_rules, patch, spending, tests_retained
from plan import LESSONS, POLICY, ROOT, plan


def replay(before, after, name, *, governance=False):
    old, new = selected(before, name), selected(after, name)
    if not new or not old.keys() <= new.keys():
        return "BLOCKED"
    # Only a governance contract may introduce policy-only cases. Keep
    # baseline integration tests and policy units distinct even for one name.
    added = new.keys() - old.keys()
    if added and (not governance or any(not key.startswith("governance.") for key in added)):
        return "BLOCKED"
    if not governance and any(key.startswith("governance.") for key in new):
        return "BLOCKED"
    if set(new.values()) != {"passed"}:
        return "FAIL"
    if set(old.values()) - {"passed", "failure"}:
        return "BLOCKED"
    return "RED_TO_GREEN" if "failure" in old.values() else "PASS"


def changed_lines(base, candidate, files):
    total = hits = 0
    diff = git("diff", "--no-renames", "-U0", base, candidate, "--", "src", "main.py", "preview.py")
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
        match = re.match(r"@@ .*? \+(\d+)(?:,(\d+))? @@", line)
        if match and path and path.endswith(".py"):
            if path not in files and match[2] != "0":
                return {"status": "BLOCKED"}
            first = int(match[1])
            changed = range(first, first + int(match[2] or 1))
            executed, missed = files.get(path, [[], []])
            hits += len(set(executed).intersection(changed))
            total += len(set(executed + missed).intersection(changed))
    return {"hit": hits, "total": total, "status": (
        "N/A" if not total else verdict(100 * hits >= POLICY["changed_line_minimum"] * total))}


def verdict(ok):
    return "PASS" if ok else "FAIL"


def evaluate(old, new):
    rows = {}
    for suite in POLICY["required_suites"]:
        a, b = old[suite], new[suite]
        if (a["dataset"], a["total_items"]) != (b["dataset"], b["total_items"]):
            raise ValueError("Dataset drift")
        for metric in POLICY["metrics"]:
            x, y = a[metric], b[metric]
            rows[suite + "." + metric] = [x, y, verdict(0 <= x <= y <= 1)]
    for name in ("grounding", "ranker"):
        key = name + "_cases_"
        a, b = old["adversarial"], new["adversarial"]
        rows[name] = [a[key+"passed"], b[key+"passed"], verdict(
            b[key+"passed"] == b[key+"total"] == a[key+"total"] > 0)]
    for key in ("false_positive_merges", "starvation_failures"):
        x, y = (obj["adversarial"][key] for obj in (old, new))
        rows[key] = [x, y, verdict(y == 0)]
    return rows


def contract_for(base, candidate):
    paths = git("diff", "--name-only", "--diff-filter=A", base, candidate, "--",
                "quality/contracts/*.json").splitlines()
    if not paths:
        return None
    if len(paths) != 1:
        raise ValueError("Ambiguous contracts")
    data = json.loads(git("show", candidate + ":" + paths[0]))
    if (data.get("kind") not in ("fix", "feature", "governance", "docs", "maintenance")
            or data.get("budget_usd") != 0 or not data.get("acceptance", "").strip()):
        raise ValueError("Invalid optional contract")
    for key in ("requirements", "lessons", "tests"):
        if not isinstance(data.get(key), list) or not all(isinstance(v, str) and v.strip() for v in data[key]):
            raise ValueError("Invalid optional contract")
    if not data["tests"] or not data["requirements"]:
        raise ValueError("Invalid optional contract")
    data["path"] = paths[0]
    return data


def compare(base, head, candidate, a, b):
    paths = git("diff", "--no-renames", "--name-only", base, candidate).splitlines()
    scope = plan(paths)
    contract = contract_for(base, candidate)
    number = int(os.environ.get("PR_NUMBER") or 0)
    added = additions(paths, base, candidate, number, git)
    lessons = {row["id"]: replay(a["cases"], b["cases"], row["test"],
                                  governance=row["area"] == "governance") for row in [*LESSONS, *added]}
    mapped = {name: replay(a["cases"], b["cases"], name, governance=contract["kind"] == "governance")
              for name in (contract or {}).get("tests", [])}
    green = {"PASS", "RED_TO_GREEN"}
    contract_ok = (contract and set(mapped.values()) <= green
                   and set(contract["lessons"]) <= lessons.keys()
                   and (contract["kind"] != "fix" or "RED_TO_GREEN" in mapped.values()))
    changed = changed_lines(base, candidate, b["lines"])
    results = evaluate(a["evaluation"], b["evaluation"])
    static = {k: list((Counter(b["static"][k]) - Counter(a["static"][k])).elements())
              for k in ("lint", "types", "format")}
    touched = git("diff", "--no-renames", "--name-only", "--diff-filter=MDT",
                  base, candidate, "--", "tests", "quality", "evals", "pytest.ini").splitlines()
    deleted = git("diff", "--no-renames", "--name-only", "--diff-filter=D",
                  base, candidate).splitlines()
    fixed = [k for k, v in a["cases"].items() if v == "failure" and b["cases"].get(k) == "passed"]
    scope["cost"] = spending(base, candidate, POLICY["cost"], git)
    scope["owner_review"] = bool(scope["cost"])
    scope["within_budget"] = [] if scope["cost"] else flagged(base, candidate, POLICY["cost"], git)
    scope["merge_rules"] = merge_rules(base, candidate, git)
    issue = lesson_issue(paths, touched, added, a, b) if number else None
    retained = tests_retained(patch(base, candidate, git), deleted) and corpora_retained(
        base, candidate, git) and issue is None
    same = (all(a[k] == b[k] for k in ("python", "packages", "inputs", "base", "candidate"))
            and a["base"] == a["revision"] == base and b["candidate"] == b["revision"] == candidate
            and a["cases"].keys() <= b["cases"].keys()
            and all(k.startswith("governance.") for k in b["cases"].keys() - a["cases"].keys())
            and a["pytest_exit"] in (0, 1) and a["policy_exit"] in (0, 1)
            and not (set(a["cases"].values()) - {"passed", "failure"}))
    gates = {
        "G01 requirements": verdict(bool(contract_ok)) if contract else "PASS",
        "G02 static": verdict(not any(static.values())),
        "G03 tests": verdict(b["pytest_exit"] == b["policy_exit"] == 0 and set(b["cases"].values()) == {"passed"}),
        "G04 evaluation": verdict(b["eval_exit"] == 0 and all(r[2] == "PASS" for r in results.values())),
        "G05 regression": verdict(retained and set(lessons.values()) <= green and changed["status"] in {"N/A", "PASS"}
                                  and b["coverage"] - a["coverage"] >= POLICY["coverage_delta_minimum"]),
        "G06 security": "BLOCKED", "G07 review": "BLOCKED",
        "G08 evidence": "PASS" if same else "BLOCKED",
    }
    return {"base": base, "head": head, "candidate": candidate, "mode": "report-only",
            "policy": POLICY["version"], "hashes": {p.name: digest(p) for p in ROOT.glob("*")
                                                   if p.suffix in (".py", ".json")},
            "tree": git("rev-parse", candidate + "^{tree}"), "scope": scope,
            "contract": contract, "acceptance": mapped, "lessons": lessons, "gates": gates,
            "lesson_issue": issue, "changed_harness": touched, "metrics": results, "new_static": static,
            "coverage": [a["coverage"], b["coverage"]], "changed_lines": changed,
            "counts": [dict(Counter(o["cases"].values())) for o in (a, b)],
            "red_to_green": fixed,
            "failed": [k for k, v in b["cases"].items() if v != "passed"]}
