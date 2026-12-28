"""Compact public receipts. Treat reports as untrusted data."""
import hashlib
import json
import re
import subprocess


def fingerprint(name):
    return hashlib.sha256(name.encode()).hexdigest()


def receipt(report):
    row = {k: report[k] for k in ("head", "base", "candidate", "tree")}
    if not all(re.fullmatch("[0-9a-f]{40}", v) for v in row.values()):
        raise ValueError("Invalid revision")
    gates = {k[:3]: v for k, v in report["gates"].items()
             if re.fullmatch("G0[1-8]", k[:3]) and v in {"PASS", "BLOCKED", "FAIL"}}
    if report.get("path") == "docs":
        ci = report.get("ci", {})
        if (report["gates"].get("G04 evaluation") != "N/A"
                or "calendar_correction" in report or not isinstance(ci, dict)
                or set(ci) != {"run", "attempt", "artifact"}
                or not all(type(value) is int and value > 0 for value in ci.values())):
            raise ValueError("Invalid documentation evidence")
        gates["G04"] = "N/A"
        row.update(path="docs", ci=ci.copy())
    if len(report["gates"]) != 8 or len(gates) != 8:
        raise ValueError("Incomplete gate set")
    row.update(pr=int(report["pr"]), policy=int(report["policy"]), advisory=True, gates=gates,
               failed=sorted({fingerprint(k) for k in report["failed"]}),
               fixed=sorted({fingerprint(k) for k in report["red_to_green"]}),
               counts=[{k: int(c.get(k, 0)) for k in ("passed", "failure", "skipped", "error")}
                       for c in report["counts"]],
               coverage=[float(n) for n in report["coverage"]],
               metrics={k: [float(a), float(b)] for k, (a, b, _) in report["metrics"].items()
                        if re.fullmatch("[a-z_.]{1,60}", k)},
               digests={k: v for k, v in {**report["hashes"], **report["inputs"]}.items()
                        if re.fullmatch("[a-z_.]{1,50}", k) and re.fullmatch("[a-f0-9]{64}", v)})
    if "calendar_correction" in report:
        from correction import BOTH, CASE, PR, original
        pin = report["calendar_correction"]
        original(pin)
        failed = [CASE] if pin == BOTH else []
        if row["pr"] != PR or report["frozen_failed"] != failed:
            raise ValueError("Unknown calendar evidence")
        row.update(calendar_correction=pin, frozen_failed=list(map(fingerprint, failed)))
    return row


def previous():
    ref = "origin/quality-evidence"
    result = subprocess.run(["git", "ls-tree", "-r", "--name-only", ref, "runs", "historical"],
                            capture_output=True, text=True)
    if result.returncode:
        return None
    return {name: json.loads(subprocess.check_output(["git", "show", f"{ref}:{name}"]))
            for name in result.stdout.splitlines() if re.fullmatch(r"(?:runs/\d+-\d+|historical/[a-f0-9]{40})\.json", name)}


def unmerged(records, base, pr, candidate):
    """Failures of tests that only other, unmerged PRs have ever contained.

    This PR cannot contain those tests, and they stay required on the PR that
    added them and on anything built from it. A test on main, a failure of this
    PR and a failure of any commit it contains are never excused.
    """
    known = {fingerprint(name) for name in base}
    try:
        commits = set(subprocess.check_output(["git", "rev-list", candidate], text=True, timeout=60).split())
    except (subprocess.SubprocessError, OSError):
        return frozenset()
    keys, own = set(), set()
    for record in (records or {}).values():
        keys.update(record["failed"])
        if not record["pr"] or record["pr"] == pr or record["head"] in commits:
            own.update(record["failed"])
    return frozenset(keys - own - known) if pr else frozenset()


def feedback(records, cases, pr, limit, head=None, gates=None, elsewhere=frozenset()):
    if records is None:
        return {"status": "BLOCKED", "reason": "archive unavailable"}
    names = {fingerprint(k): k for k in cases}
    failed = {}
    bad_heads = set()
    if pr and head and "FAIL" in (gates or {}).values():
        bad_heads.add(head)
    for run, record in records.items():
        if pr and record["pr"] == pr and "FAIL" in record["gates"].values():
            bad_heads.add(record["head"])
        for key in record["failed"]:
            failed.setdefault(key, []).append(run)
    replayed = []
    for key, runs in failed.items():
        name = names.get(key)
        replayed.append({"case": name or key, "runs": sorted(runs),
                         "outcome": cases.get(name, "another PR" if key in elsewhere else "missing")})
    escalate = len(bad_heads) >= limit and (head is None or "FAIL" in (gates or {}).values())
    blocked = escalate or any(row["outcome"] not in ("passed", "another PR") for row in replayed)
    return {"status": "BLOCKED" if blocked else "PASS", "escalate": escalate,
            "failed_heads": len(bad_heads), "prior_failures": replayed}
