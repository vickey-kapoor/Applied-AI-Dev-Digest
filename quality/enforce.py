"""Default-branch only. No candidate checkout, artifact code or shell interpolation."""
import json
import subprocess

import correction
from plan import POLICY
from report import review
from routine import merge_rules, spending
from trusted import api, dispatch, git, lineage

CONTEXT = "verified-quality"
REQUIRED = {CONTEXT, "Python tests"}
# A branch update made by the recheck starts its checks through a dispatch.
EVENTS = ("pull_request", "workflow_dispatch")
APPROVAL = "approve-cost.yml"
ENVIRONMENT = "cost-approval"
ALERT = "owner-alert.yml"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def validate(report, record, run, *, protected=False):
    require(run["conclusion"] == "success" and run["event"] in EVENTS,
            "Unsuccessful or non-PR run")
    expected = {f"G0{i}": "PASS" for i in range(1, 9)}
    docs = record.get("path") == "docs"
    if docs:
        expected["G04"] = "N/A"
    require(record.get("path") == report.get("path")
            and record["policy"] == POLICY["version"] and report["decision"] == "PASS"
            and record["gates"] == expected
            and not record["failed"] and report["scope"]["owner_review"] is protected
            and report["history"]["status"] == "PASS" and not report["history"]["escalate"],
            "Missing or unsuccessful evidence")
    if docs:
        require(run["event"] == "pull_request" and not protected and report["contract"] is None
                and record["ci"] == report["ci"] and not record["fixed"]
                and not record["coverage"] and not record["metrics"]
                and len(record["counts"]) == 1 and record["counts"][0]["passed"] > 0
                and not any(record["counts"][0].get(k) for k in ("failure", "error", "skipped"))
                and {"base.json", "candidate.json", "tests.json"} <= record["digests"].keys(),
                "Incomplete documentation evidence")
        return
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
    required = ["security"]
    if record.get("path") == "docs":
        required.extend(["measure (base)", "measure (candidate)"])
    for name in required:
        job, = [row for row in jobs["jobs"] if row["name"] == name]
        require(job["run_id"] == record["run"] and job["head_sha"] == record["head"]
                and 1 <= job["run_attempt"] <= record["attempt"]
                and job["status"] == "completed" and job["conclusion"] == "success",
                f"{name} missing, stale or unsuccessful")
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
    if record.get("path") == "docs":
        from docs_scope import docs_paths

        # The synthetic merge is not in a default-branch checkout. Its parents
        # and tree were checked above using GitHub's own Git object.
        require(contract is None and docs_paths(base, head, git), "Not a documentation-only change")
    paths = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z",
                                     base, head]).decode().split("\0")[:-1]
    if record.get("pr") == correction.PR or "calendar_correction" in record:
        pin = correction.match(base, head)
        require(record.get("pr") == correction.PR and pin
                and pin == record.get("calendar_correction"), "Calendar evidence mismatch")
        return True  # Protected, always requires independent review and manual merge.
    deleted = git("diff", "--no-renames", "--name-only", "--diff-filter=D", base, head).splitlines()
    protected = bool(spending(base, head, POLICY["cost"], git))
    for path in set(paths) - set(deleted):
        require(git("ls-tree", head, "--", path).startswith("100644 blob "), "Unsafe file type")
    if contract is None:
        return protected
    form = contract["path"]
    require(not git("ls-tree", base, "--", form)
            and json.loads(git("show", head + ":" + form)) == {k: v for k, v in contract.items() if k != "path"},
            "Contract mismatch")
    return protected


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


def approval_runs(number, heads):
    """Requests on main for these exact heads. The run title carries the PR and head."""
    titles = {f"Cost approval for PR #{number} at {head}" for head in heads}
    runs = []
    for page in range(1, 11):  # GitHub returns at most 1000 filtered runs.
        found = api(f"/actions/workflows/{APPROVAL}/runs?event=workflow_dispatch&branch=main&per_page=100&page={page}")
        runs += found["workflow_runs"]
        if len(runs) >= found["total_count"] or not found["workflow_runs"]:
            break
    # A missing run could hold a rejection, so an older approval must not decide.
    require(len(runs) >= found["total_count"], "Incomplete approval history")
    return [run for run in runs
            if run["display_title"] in titles and run["head_branch"] == "main"
            and run["event"] == "workflow_dispatch" and run["path"] == ".github/workflows/" + APPROVAL]


def owner_approved(pr, record):
    """Only an owner action bound to these changes can approve a cost."""
    owner = pr.get("base", {}).get("repo", {}).get("owner", {})
    if owner.get("type") != "User" or not owner.get("id"):
        return False

    def human(actor):
        return (actor or {}).get("type") == "User" and actor.get("id") == owner["id"]

    number = record["pr"]
    # Merging main leaves the approved changes as they were.
    heads = lineage(record["head"])
    for run in approval_runs(number, heads):  # Newest first.
        decisions = [row for row in api(f"/actions/runs/{run['id']}/approvals")
                     if any(e["name"] == ENVIRONMENT for e in row["environments"]) and human(row["user"])]
        if decisions:
            return all(row["state"] == "approved" for row in decisions)
    if pr["user"]["id"] != owner["id"]:
        reviews = api(f"/pulls/{number}/reviews?per_page=100")
        if len(reviews) >= 100:
            return False
        for review_item in reversed(reviews):
            if human(review_item["user"]) and review_item["state"] in (
                    "APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                if review_item["state"] == "CHANGES_REQUESTED":
                    return False
                if (review_item["state"] == "APPROVED" and review_item["commit_id"] in heads
                        and not review_item.get("performed_via_github_app")):
                    return True
                break  # A stale review cannot decide the new head. Check the label.
    present = {item["name"] for item in pr["labels"]}
    label = next(("squash-" + head for head in heads if "squash-" + head in present), None)
    if label is None:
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


def announce(record, repo):
    """Tell the owner about a merge rule that changes without their approval."""
    files = merge_rules(record["base"], record["head"], git)
    if files:
        shown = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
        dispatch(repo, ALERT, dict(ref="main", inputs=dict(message=(
            f"For your information, nothing to do. PR #{record['pr']} changes merge rules and can now merge "
            f"on its tests and review, without your approval: {shown[:500]}. "
            f"https://github.com/{repo}/pull/{record['pr']}"))))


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
                "A cost change requires current owner authorization")
        eligible = mode == "merge" and record["pr"] != correction.PR
        require(eligible or not protected or not pr.get("auto_merge"), "Manual merge only")
        latest = api(f"/actions/runs/{record['run']}")
        require(latest["run_attempt"] == record["attempt"] and latest["conclusion"] == "success",
                "Superseded run")
        if record.get("path") == "docs":
            from docs_report import verify_ci

            require(verify_ci(report, api), "Missing or superseded Python tests")
        if eligible or record.get("path") == "docs":
            require(strict(api("/rules/branches/main")), "Missing strict GitHub Actions checks")
        if eligible:
            ready = current(record, repo)
            squash_only(ready)
            require(not protected or owner_approved(ready, record), "Owner authorization changed")
            enroll(ready, record["head"])
            # The required status remains pending during native enrollment.
            final = current(record, repo)
            squash_only(final)
            require(not protected or owner_approved(final, record), "Owner authorization changed")
        if not protected:
            # Before the status, so no such change can merge unannounced, even by hand.
            announce(record, repo)
    except Exception:
        status("failure")
        raise
    status("success")
