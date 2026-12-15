"""Default-branch only. No candidate checkout, artifact code or shell interpolation."""
import json
import os
import subprocess

from measure import git
from plan import POLICY
from report import api, review
from routine import routine

CONTEXT = "verified-quality"
REQUIRED = {CONTEXT, "Python tests"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def validate(report, record, run, *, owner_verified=False):
    require(run["conclusion"] == "success" and run["event"] == "pull_request",
            "Unsuccessful or non-PR run")
    require(record["policy"] == POLICY["version"] and report["decision"] == "PASS"
            and record["gates"] == {f"G0{i}": "PASS" for i in range(1, 9)}
            and not record["failed"] and report["scope"]["owner_review"] is owner_verified
            and report["history"]["status"] == "PASS" and not report["history"]["escalate"]
            and (owner_verified or not report["changed_harness"]), "Missing or unsuccessful evidence")
    require(len(record["counts"]) == 2 and record["counts"][1]["passed"] > 0
            and len(record["coverage"]) == 2 and record["metrics"]
            and {"base.json", "candidate.json"} <= record["digests"].keys(),
            "Incomplete measurements")


def current(record, repo, owner_required=False):
    pr = api(f"/pulls/{record['pr']}")
    require(pr["state"] == "open" and pr["draft"] is False
            and pr["base"]["ref"] == "main" and pr["base"]["sha"] == record["base"]
            and pr["head"]["repo"]["full_name"] == repo
            and pr["head"]["sha"] == record["head"]
            and pr["merge_commit_sha"] == record["candidate"] and pr["mergeable"] is True,
            "Draft, stale or unmergeable revision")
    require(review(record["pr"], record["head"], record["base"], owner_required=owner_required)[0] == "PASS",
            "No current independent approval")


def inspect_tree(record, contract):
    base, head = record["base"], record["head"]
    require(git("rev-parse", "HEAD") == base and git("merge-base", base, head) == base,
            "Update from main and rerun")
    commit = api("/git/commits/" + record["candidate"])
    require([p["sha"] for p in commit["parents"]] == [base, head]
            and commit["tree"]["sha"] == record["tree"] == git("rev-parse", head + "^{tree}"),
            "Integration tree mismatch")
    paths = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z",
                                     base, head]).decode().split("\0")[:-1]
    changed = git("diff", "--no-renames", "--name-only", "--diff-filter=MDT",
                  base, head, "--", "tests", "quality", "evals", "pytest.ini")
    if not routine(paths, contract, changed):
        return True
    for path in paths:
        require(git("ls-tree", head, "--", path).startswith("100644 blob "), "Unsafe file type")
    if contract is None:
        return False
    form = contract["path"]
    require(not git("ls-tree", base, "--", form)
            and json.loads(git("show", head + ":" + form)) == {k: v for k, v in contract.items() if k != "path"},
            "Contract mismatch")
    return False


def strict(rules):
    return any(rule["type"] == "required_status_checks"
               and rule["parameters"]["strict_required_status_checks_policy"] is True
               and REQUIRED <= {item["context"] for item in rule["parameters"]["required_status_checks"]
                                if item.get("integration_id") == 15368}
               for rule in rules)


def send(path, payload, method="POST"):
    repo = os.environ["GITHUB_REPOSITORY"]
    return json.loads(subprocess.check_output(
        ["gh", "api", "--method", method, "--input", "-", f"repos/{repo}{path}"],
        input=json.dumps(payload).encode()))


def request_fix(record, url):
    """Ask the connector once per failing revision. Never execute PR instructions here."""
    from history import previous

    pr = api(f"/pulls/{record['pr']}")
    if (pr["draft"] or pr["state"] != "open" or pr["head"]["sha"] != record["head"]
            or pr["base"]["sha"] != record["base"] or pr["base"]["ref"] != "main"
            or pr["user"]["id"] != pr["base"]["repo"]["owner"]["id"]):
        return
    records = previous()
    if records is None:
        return
    failures = {r["head"] for r in records.values()
                if r["pr"] == record["pr"] and "FAIL" in r["gates"].values()}
    marker = "<!-- quality-fix " + record["head"] + " -->"
    path = f"/issues/{record['pr']}/comments"
    messages = api(path + "?per_page=100")
    if len(messages) >= 100 or any(marker in (m["body"] or "") for m in messages):
        return
    if len(failures | {record["head"]}) >= POLICY["max_fix_rounds"]:
        return
    send(path, {"body": f"@codex Fix the failing checks for {record['head']}. "
          f"Use {url} as evidence. Keep checks and thresholds intact. "
          f"Push a tested correction to this PR only. Do not merge or deploy.\n\n{marker}"})


def enforce(report, record, run, repo, mode):
    require(mode in {"check", "merge"}, "Unknown enforcement mode")
    url = f"https://github.com/{repo}/actions/runs/{record['run']}/attempts/{record['attempt']}"

    def status(state):
        send("/statuses/" + record["head"], dict(state=state, context=CONTEXT, target_url=url,
             description=f"Evidence for PR #{record['pr']} against {record['base'][:12]}"))

    status("pending")
    if report["decision"] in ("BLOCKED", "FAIL") or run["conclusion"] != "success":
        status("failure")
        print("Evidence denied for PR", record["pr"], url)
        if (mode == "merge" and report["decision"] == "FAIL"
                and record.get("policy") == POLICY["version"] and "FAIL" in record["gates"].values()
                and "failed_heads" in report["history"] and not inspect_tree(record, report["contract"])):
            request_fix(record, url)
        return
    try:
        owner_required = inspect_tree(record, report["contract"]) is True
        current(record, repo, owner_required)
        validate(report, record, run, owner_verified=owner_required)
        latest = api(f"/actions/runs/{record['run']}")
        require(latest["run_attempt"] == record["attempt"] and latest["conclusion"] == "success",
                "Superseded run")
    except Exception:
        status("failure")
        raise
    status("success")
    if mode == "merge" and not owner_required:
        require(strict(api("/rules/branches/main")), "Missing strict GitHub Actions checks")
        current(record, repo)
        result = send(f"/pulls/{record['pr']}/merge", dict(sha=record["head"], merge_method="squash",
                      commit_message=f"Verified evidence {url}"), "PUT")
        require(result["merged"] is True, "GitHub refused merge")
        print("Merged", record["pr"], result["sha"], url)
