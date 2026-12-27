"""Single-run test evidence for a proved documentation-only integration."""

from collections import Counter
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import zipfile

from lesson_proof import selected
from measure import cases, digest, documentation, git
from plan import LESSONS, POLICY, ROOT

IDENTITY = ("repo", "pr", "base", "head", "candidate", "tree")


def run_tests(target):
    """Run the normal suite together with governance and historical cases."""
    env = os.environ
    sha = git("rev-parse", "HEAD")
    if sha != env["CANDIDATE"] or not documentation(env["BASE"], sha):
        raise ValueError("Unexpected documentation test revision")
    memory = Path("tests/test_quality_memory.py")
    with memory.open("xb") as out:
        out.write((ROOT / "replay.py").read_bytes())
    xml = target.with_suffix(".xml")
    subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "quality", "--junitxml", str(xml)],
        check=True,
    )
    outcomes = {
        ("governance." if name.startswith("quality.") else "") + name: state
        for name, state in cases(xml).items()
    }
    result = dict(
        path="docs",
        repo=env["GITHUB_REPOSITORY"],
        pr=int(env["PR_NUMBER"]),
        base=env["BASE"],
        head=env["HEAD_SHA"],
        candidate=sha,
        tree=git("rev-parse", "HEAD^{tree}"),
        run=int(env["GITHUB_RUN_ID"]),
        attempt=int(env["GITHUB_RUN_ATTEMPT"]),
        cases=outcomes,
    )
    target.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")


def _tests(report, api):
    """Accept just the latest CI execution for this exact PR integration."""
    head = report["head"]
    runs = api(
        f"/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"
    )
    if runs["total_count"] != len(runs["workflow_runs"]):
        raise ValueError("Incomplete CI history")
    matched = [
        r
        for r in runs["workflow_runs"]
        if r["event"] == "pull_request"
        and r["head_sha"] == head
        and r["path"] == ".github/workflows/ci.yml"
        and r["head_repository"]["full_name"] == report["repo"]
    ]
    if not matched:
        return None
    run = max(matched, key=lambda row: row["id"])
    if run["status"] != "completed" or not run["pull_requests"]:
        return None
    (pr,) = [p for p in run["pull_requests"] if p["number"] == report["pr"]]
    if (
        pr["head"]["sha"] != head
        or pr["base"]["sha"] != report["base"]
        or pr["base"]["ref"] != "main"
    ):
        raise ValueError("Superseded CI revision")
    number, attempt = int(run["id"]), int(run["run_attempt"])
    (job,) = api(f"/actions/runs/{number}/attempts/{attempt}/jobs")["jobs"]
    if (
        run["conclusion"] != "success"
        or job["status"] != "completed"
        or job["name"] != "Python tests"
        or job["head_sha"] != head
        or job["run_id"] != number
        or job["run_attempt"] != attempt
        or job["conclusion"] != "success"
    ):
        raise ValueError("CI did not pass for this integration")
    artifacts = api(f"/actions/runs/{number}/artifacts?per_page=100")["artifacts"]
    matches = [
        item
        for item in artifacts
        if item["name"] == f"docs-tests-{report['candidate']}-{attempt}"
    ]
    if not matches:
        return None  # The job can finish before the artifact appears.
    (artifact,) = matches
    if artifact["expired"] or artifact["size_in_bytes"] > 2_000_000:
        raise ValueError("Missing or oversized test evidence")
    ci = dict(run=number, attempt=attempt, artifact=int(artifact["id"]))
    bundle = subprocess.check_output(
        [
            "gh",
            "api",
            f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{ci['artifact']}/zip",
        ],
        timeout=30,
    )
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        (item,) = archive.infolist()
        if item.filename != "tests.json" or item.file_size > 2_000_000:
            raise ValueError("Invalid test evidence")
        return ci, archive.read(item)


def verify_ci(report, api):
    """The main controller rechecks provenance, without executing the PR."""
    try:
        result = _tests(report, api)
    except (
        KeyError,
        ValueError,
        TypeError,
        OSError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ):
        return False
    return bool(
        result
        and result[0] == report["ci"]
        and sha256(result[1]).hexdigest() == report["inputs"]["tests.json"]
    )


def validate_inputs(report, a, b, tests):
    """Recheck the two static measurements and the single test run."""
    if (
        a["revision"] != report["base"]
        or b["revision"] != report["candidate"]
        or any(x["path"] != "docs" for x in (a, b, tests))
        or any(
            a[k] != b[k] for k in ("python", "platform", "packages", "inputs", "static")
        )
        or set(a["static"]) != {"lint", "format", "types"}
        or not all(isinstance(v, list) for v in a["static"].values())
        or not a["inputs"]
        or not a["packages"]
    ):
        raise ValueError("Static measurements do not match")
    for side in (a, b):
        if (
            any(side[k] != report[k] for k in ("base", "candidate"))
            or [c["argv"][0] for c in side["commands"]]
            != ["pip", "ruff", "ruff", "mypy"]
            or any(c["code"] not in (0, 1) for c in side["commands"])
        ):
            raise ValueError("Incomplete static measurement")
    outcomes = tests["cases"]
    if (
        any(tests[k] != report[k] for k in IDENTITY)
        or any(tests[k] != report["ci"][k] for k in ("run", "attempt"))
        or not outcomes
        or set(outcomes.values()) != {"passed"}
        or [dict(Counter(outcomes.values()))] != report["counts"]
    ):
        raise ValueError("Invalid CI case identities or outcomes")
    # Existing named cases (including the governance suite and memory) still run.
    for row in LESSONS:
        names = selected(outcomes, row["test"])
        if not names or (
            row["area"] != "governance"
            and any(n.startswith("governance.") for n in names)
        ):
            raise ValueError("Missing historical test")


def assemble(base, head, candidate, number, a, b, folder, api):
    if (
        not documentation(base, candidate)
        or head != os.environ["HEAD_SHA"]
        or number <= 0
    ):
        raise ValueError("Unproven documentation-only scope")
    report = dict(
        path="docs",
        base=base,
        head=head,
        candidate=candidate,
        pr=number,
        tree=git("rev-parse", candidate + "^{tree}"),
        repo=os.environ["GITHUB_REPOSITORY"],
        policy=POLICY["version"],
        scope={"owner_review": False, "cost": []},
        contract=None,
        failed=[],
        red_to_green=[],
        coverage=[],
        metrics={},
        hashes={p.name: digest(p) for p in ROOT.glob("*.py")},
        gates={
            "G01 requirements": "PASS",
            "G02 static": "PASS",
            "G03 tests": "PASS",
            "G04 evaluation": "N/A",
            "G05 regression": "PASS",
            "G06 security": "BLOCKED",
            "G07 review": "BLOCKED",
            "G08 evidence": "PASS",
        },
    )
    deadline = time.monotonic() + 600  # Match the CI job budget.
    while time.monotonic() < deadline:
        result = _tests(report, api)
        if result:
            break
        time.sleep(10)
    else:
        raise ValueError("CI evidence unavailable. Run the full checks.")
    report["ci"], data = result
    tests = json.loads(data)
    report["counts"] = [dict(Counter(tests["cases"].values()))]
    validate_inputs(report, a, b, tests)
    (folder / "tests.json").write_bytes(data)
    return report, tests["cases"]


if __name__ == "__main__":
    if sys.argv[1] == "scope":
        allowed = documentation(os.environ["BASE"], os.environ["CANDIDATE"])
        print("docs=" + str(allowed).lower())
    else:
        run_tests(Path(sys.argv[1]))
