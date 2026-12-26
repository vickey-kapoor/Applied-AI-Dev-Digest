"""Default-branch only. No candidate checkout, artifact code or shell interpolation."""
import json
import subprocess

import correction
from measure import git
from plan import POLICY
from report import api, review
from routine import LEDGER, additions, routine

CONTEXT = "verified-quality"
REQUIRED = {CONTEXT, "Python tests"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def validate(report, record, run, *, protected=False):
    require(run["conclusion"] == "success" and run["event"] == "pull_request",
            "Unsuccessful or non-PR run")
    require(record["policy"] == POLICY["version"] and report["decision"] == "PASS"
            and record["gates"] == {f"G0{i}": "PASS" for i in range(1, 9)}
            and not record["failed"] and report["scope"]["owner_review"] is protected
            and report["history"]["status"] == "PASS" and not report["history"]["escalate"]
            and (protected or all(path == LEDGER or path.startswith("tests/")
                                  for path in report["changed_harness"])),
            "Missing or unsuccessful evidence")
    require(len(record["counts"]) == 2 and record["counts"][1]["passed"] > 0
            and len(record["coverage"]) == 2 and record["metrics"]
            and {"base.json", "candidate.json"} <= record["digests"].keys(),
            "Incomplete measurements")


def current(record, repo):
    pr = api(f"/pulls/{record['pr']}")
    require(pr["state"] == "open" and pr["draft"] is False
            and pr["base"]["ref"] == "main" and pr["base"]["sha"] == record["base"]
            and pr["head"]["repo"]["full_name"] == repo
            and pr["head"]["sha"] == record["head"]
            and pr["merge_commit_sha"] == record["candidate"] and pr["mergeable"] is True,
            "Draft, stale or unmergeable revision")
    # A report-only rerun can reuse a successful security job from a prior attempt.
    jobs = api(f"/actions/runs/{record['run']}/jobs?filter=latest&per_page=100")
    require(jobs["total_count"] == len(jobs["jobs"]), "Incomplete job history")
    security, = [job for job in jobs["jobs"] if job["name"] == "security"]
    require(security["run_id"] == record["run"] and security["head_sha"] == record["head"]
            and 1 <= security["run_attempt"] <= record["attempt"]
            and security["status"] == "completed" and security["conclusion"] == "success",
            "Security check missing, stale or unsuccessful")
    require(review(record["pr"], record["head"], record["base"], codex=True)[0] == "PASS",
            "No current independent approval")
    return pr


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
    if record.get("pr") == correction.PR or "calendar_correction" in record:
        pin = correction.match(base, head)
        require(record.get("pr") == correction.PR and pin
                and pin == record.get("calendar_correction"), "Calendar evidence mismatch")
        return True  # Protected, always requires independent review and manual merge.
    changed = git("diff", "--no-renames", "--name-only", "--diff-filter=MDT",
                  base, head, "--", "tests", "quality", "evals", "pytest.ini")
    deleted = git("diff", "--no-renames", "--name-only", "--diff-filter=D", base, head).splitlines()
    added = additions(paths, base, head, record["pr"], git)
    if not routine(paths, contract, changed.splitlines(), deleted=deleted, added=added,
                   protected=POLICY["protected"], fixed=set(record["fixed"])):
        return True
    for path in set(paths) - set(deleted):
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


def send(path, payload):
    return json.loads(subprocess.check_output(
        ["gh", "api", "--input", "-", path], input=json.dumps(payload).encode()))


def enroll(pr, head):
    # Native auto-merge waits on the pending verified-quality status. No direct merge fallback.
    if pr.get("auto_merge"):
        return
    result = send("graphql", {
        "query": """mutation($id:ID!, $head:GitObjectID!) {
          enablePullRequestAutoMerge(input:{pullRequestId:$id, expectedHeadOid:$head,
                                           mergeMethod:SQUASH}) { pullRequest { id } }
        }""",
        "variables": {"id": pr["node_id"], "head": head}})
    require(result["data"]["enablePullRequestAutoMerge"]["pullRequest"]["id"] == pr["node_id"],
            "GitHub did not accept auto-merge")


def owner_approved(pr, record):
    """Only a head-bound owner action can opt sensitive work into squash."""
    owner = pr.get("base", {}).get("repo", {}).get("owner", {})
    if owner.get("type") != "User" or not owner.get("id"):
        return False

    def human(actor):
        return (actor or {}).get("type") == "User" and actor.get("id") == owner["id"]

    number, head = record["pr"], record["head"]
    if pr["user"]["id"] != owner["id"]:
        reviews = api(f"/pulls/{number}/reviews?per_page=100")
        if len(reviews) >= 100:
            return False
        for review_item in reversed(reviews):
            if human(review_item["user"]) and review_item["state"] in (
                    "APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                if review_item["state"] == "CHANGES_REQUESTED":
                    return False
                if (review_item["state"] == "APPROVED" and review_item["commit_id"] == head
                        and not review_item.get("performed_via_github_app")):
                    return True
                break  # A stale review cannot decide the new head. Check the label.
    label = "squash-" + head
    if label not in {item["name"] for item in pr["labels"]}:
        return False
    events = api(f"/issues/{number}/events?per_page=100")
    if len(events) >= 100:
        return False
    for event in reversed(events):
        if event["event"] in ("labeled", "unlabeled") and event["label"]["name"] == label:
            return (event["event"] == "labeled" and human(event.get("actor"))
                    and "performed_via_github_app" in event and event["performed_via_github_app"] is None)
    return False


def squash_only(pr):
    if pr and "auto_merge" in pr and pr["auto_merge"]:
        require(pr["auto_merge"].get("merge_method") == "squash",
                "Existing auto-merge must use squash")


def enforce(report, record, run, repo, mode):
    require(mode in {"check", "merge"}, "Unknown enforcement mode")
    url = f"https://github.com/{repo}/actions/runs/{record['run']}/attempts/{record['attempt']}"

    def status(state):
        send(f"repos/{repo}/statuses/" + record["head"], dict(state=state, context=CONTEXT, target_url=url,
             description=f"Evidence for PR #{record['pr']} against {record['base'][:12]}"))

    status("pending")
    if report["decision"] in ("BLOCKED", "FAIL") or run["conclusion"] != "success":
        status("failure")
        print("Evidence denied for PR", record["pr"], url)
        return
    try:
        protected = inspect_tree(record, report["contract"]) is True
        validate(report, record, run, protected=protected)
        pr = current(record, repo)
        squash_only(pr)
        require(not protected or owner_approved(pr, record),
                "Protected status requires current owner authorization")
        eligible = mode == "merge" and record["pr"] != correction.PR
        require(eligible or not protected or not pr.get("auto_merge"), "Manual merge only")
        latest = api(f"/actions/runs/{record['run']}")
        require(latest["run_attempt"] == record["attempt"] and latest["conclusion"] == "success",
                "Superseded run")
        if eligible:
            require(strict(api("/rules/branches/main")), "Missing strict GitHub Actions checks")
            ready = current(record, repo)
            squash_only(ready)
            require(not protected or owner_approved(ready, record), "Owner authorization changed")
            enroll(ready, record["head"])
            # The required status remains pending during native enrollment.
            final = current(record, repo)
            squash_only(final)
            require(not protected or owner_approved(final, record), "Owner authorization changed")
    except Exception:
        status("failure")
        raise
    status("success")
