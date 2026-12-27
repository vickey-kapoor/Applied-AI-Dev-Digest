"""Measure one immutable git revision in a disposable, read-only CI job."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

import correction
from plan import ROOT


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(target, revision, *paths):
    # Materialize tracked regular files only. Never follow links into the runner.
    entries = git("ls-tree", "-r", "-z", revision, "--", *paths)
    for entry in entries.split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        mode, _, sha = meta.split()
        if mode not in {"100644", "100755"}:
            raise ValueError("Unsupported tree entry")
        dest = target / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(subprocess.check_output(["git", "cat-file", "blob", sha]))
        if mode == "100755":
            dest.chmod(0o755)


def cases(path, *, evidence=None):
    results = {}
    if evidence is not None:
        evidence["case_files"] = {}
        evidence["assertion_failures"] = []
    for node in ET.parse(path).iter("testcase"):
        key = node.attrib["classname"] + "::" + node.attrib["name"]
        if key in results:
            raise ValueError("Duplicate testcase")
        results[key] = next((k for k in ("error", "failure", "skipped") if node.find(k) is not None), "passed")
        if evidence is not None:
            evidence["case_files"][key] = node.get("file")
            failure = node.find("failure")
            if failure is not None and re.match(
                r"(?:assert |AssertionError(?:$|:)|Failed: DID NOT (?:RAISE|WARN)\b)",
                failure.get("message", ""),
            ):
                evidence["assertion_failures"].append(key)
    return results


def materialize(work, base, candidate, revision):
    snapshot(work, revision)
    # Reapply the frozen baseline harness to both sides. Add new tests to the
    # baseline too, so a fix must fail an assertion before it passes.
    snapshot(work, base, "tests", "evals", "pytest.ini")
    added = git("diff", "--no-renames", "--diff-filter=A", "--name-only",
                base, candidate, "--", "tests").splitlines()
    # Share only new data at the two approved paths. A later edit is
    # already covered by the frozen base snapshot above.
    scope = {"evals/v2_scope_dataset.json", "evals/v2_scope_holdout.json"}
    added.extend(path for path in git("diff", "--no-renames", "--diff-filter=A",
                "--name-only", base, candidate, "--", *sorted(scope)).splitlines()
                 if path in scope)
    if added:
        snapshot(work, candidate, *added)


def documentation(base, candidate):
    from docs_scope import docs_only

    env = os.environ
    return (env.get("GITHUB_EVENT_NAME") == "pull_request" and env.get("DOCS_ELIGIBLE") == "true"
            and env.get("BASE") == base and env.get("CANDIDATE") == candidate
            and docs_only(base, env.get("HEAD_SHA", ""), candidate, git))


def measure(base, candidate, revision, tmp, *, replay=False):
    work = tmp / "tree"
    materialize(work, base, candidate, revision)
    if replay:
        if not correction.match(base, candidate):
            raise ValueError("Unpinned calendar replay")
        snapshot(work, candidate, correction.CLOCK, correction.WATCHDOG)
    (work / "tests/test_quality_memory.py").write_bytes((ROOT / "replay.py").read_bytes())
    files = [p for d in ("tests", "evals") for p in (work / d).rglob("*") if p.is_file()]
    evidence = {
        "revision": revision, "base": base, "candidate": candidate,
        "python": platform.python_version(), "platform": platform.system(),
        "inputs": {str(p.relative_to(work)): digest(p) for p in sorted(files)},
        "commands": [], "packages": {},
    }
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp), "PYTHONHASHSEED": "0",
           "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC"}

    def run(*cmd):
        start = time.monotonic()
        process = subprocess.run([sys.executable, "-m", *cmd], cwd=work, env=env,
                                 capture_output=True, text=True, timeout=360)
        evidence["commands"].append({"argv": list(cmd), "code": process.returncode,
                                     "seconds": round(time.monotonic() - start, 2)})
        return process.returncode, process.stdout

    _, packages = run("pip", "list", "--format=json", "--disable-pip-version-check")
    evidence["packages"] = {p["name"]: p["version"] for p in json.loads(packages)}
    evidence["static"] = {}
    for tool, args in {
        "lint": ["ruff", "check", "--isolated", "--output-format=json"],
        "format": ["ruff", "format", "--isolated", "--check", "--diff"],
        "types": ["mypy", "--ignore-missing-imports", "--no-error-summary", "--config-file=/dev/null"],
    }.items():
        code, output = run(*args, "src", "main.py", "preview.py")
        if code not in (0, 1) or (code and not output.strip()):
            raise ValueError(f"{tool} failed to run")
        if tool == "lint":
            findings = [p["filename"].split(str(work) + "/")[-1] + ":" + str(p["code"])
                        for p in json.loads(output)]
        elif tool == "format":
            findings = re.findall(r"^--- (.+)$", output, re.M)
        else:
            findings = re.findall(r"^(.+?):\d+: error: .*?  \[(.+?)\]$", output, re.M)
            findings = [f"{path}:{rule}" for path, rule in findings]
        if code and not findings:
            raise ValueError(f"Unrecognized {tool} output")
        evidence["static"][tool] = sorted(findings)
    if not replay and documentation(base, candidate):
        evidence["path"] = "docs"
        return evidence
    code, _ = run("pytest", "-o", "addopts=", "-o", "junit_family=xunit1", "-q", "--tb=no", "--junitxml=cases.xml",
                  "--cov=src", "--cov=main", "--cov=preview", "--cov-report=json:coverage.json")
    evidence["pytest_exit"] = code
    evidence["cases"] = cases(work / "cases.xml", evidence=evidence)
    policy_exit, _ = run("pytest", "quality", "-o", "addopts=", "-q", "--tb=no",
                         "--junitxml=policy-cases.xml")
    evidence["policy_exit"] = policy_exit
    policy_cases = cases(work / "policy-cases.xml")
    if not policy_cases:
        raise ValueError("No governance tests collected")
    evidence["cases"].update({"governance." + name: state for name, state in policy_cases.items()})
    cov = json.loads((work / "coverage.json").read_text())
    evidence["coverage"] = cov["totals"]["percent_covered"]
    evidence["lines"] = {name: [row["executed_lines"], row["missing_lines"]]
                         for name, row in cov["files"].items()}
    code, output = run("evals.run_eval", "--mode", "deterministic")
    evidence["eval_exit"] = code
    evidence["evaluation"] = json.loads(output[re.search(r"^\{$", output, re.M).start():])
    if (not replay and os.environ.get("PR_NUMBER") == str(correction.PR)
            and correction.match(base, candidate)):
        evidence["clock_failure"] = correction.clock_failure(work / "cases.xml")
        # Fresh tree, home, test process, policy tests, coverage and evaluations.
        with tempfile.TemporaryDirectory() as other:
            evidence["calendar_replay"] = measure(
                base, candidate, revision, Path(other), replay=True)
    return evidence


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("base")
    cli.add_argument("candidate")
    cli.add_argument("side", choices=["base", "candidate"])
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = measure(args.base, args.candidate, getattr(args, args.side), Path(tmp))
        args.output.write_text(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
