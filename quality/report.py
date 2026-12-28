"""Render advisory evidence. Never grant a merge or execute artifacts."""
import json
import os
from pathlib import Path
import subprocess
import time
from datetime import datetime, timezone

import correction
from reviews import DEPENDABOT, decision, threads_clear, version_update
from compare import compare
from measure import digest
from plan import LESSONS, POLICY
from history import feedback, previous, unmerged


def api(path):
    result = subprocess.run(["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + path],
                            timeout=30, capture_output=True, check=True)
    return json.loads(result.stdout)


def _original_attempt(job, jobs):
    """Bind an Actions copy to the unique execution that uploaded its artifact."""
    fields = ("run_id", "head_sha", "name", "runner_id", "started_at", "completed_at")
    if (
        job["run_id"] != int(os.environ["GITHUB_RUN_ID"])
        or job["head_sha"] != os.environ["HEAD_SHA"]
        or job["status"] != "completed"
        or not all(job[key] for key in fields)
    ):
        raise ValueError("Invalid measurement identity")
    originals = [
        row["run_attempt"]
        for row in jobs
        if all(row[key] == job[key] for key in fields)
        and row["status"] == "completed"
        and row["conclusion"] == "success"
        and 1 <= row["run_attempt"] < job["run_attempt"]
        and row["created_at"] <= row["started_at"] <= row["completed_at"]
    ]
    if len(originals) != 1:
        raise ValueError("Missing or ambiguous original measurement")
    return originals[0]


def producers(jobs, attempt):
    result = {}
    history = None
    for side in ("base", "candidate"):
        (job,) = [j for j in jobs if j["name"] == f"measure ({side})"]
        number = int(job["run_attempt"])
        if job["conclusion"] != "success" or not 1 <= number <= attempt:
            raise ValueError("Missing successful measurement")
        # Actions can copy completed jobs into a later attempt with new IDs.
        # The copy is created after execution and uploads no new artifact.
        if job.get("created_at") and job["created_at"] > job["completed_at"]:
            if history is None:
                run = int(os.environ["GITHUB_RUN_ID"])
                history = api(f"/actions/runs/{run}/jobs?filter=all&per_page=100")
                if history["total_count"] != len(history["jobs"]):
                    raise ValueError("Incomplete measurement history")
            number = _original_attempt(job, history["jobs"])
        result[side] = number
    return result


def review(number, head, base, *, codex=False):
    # A reaction has no reliable reviewed SHA. Require explicit head-bound evidence.
    pr = api(f"/pulls/{number}")
    if pr["head"]["sha"] != head or pr["base"]["sha"] != base or pr["state"] != "open":
        return "BLOCKED", "stale revision"
    reviews = api(f"/pulls/{number}/reviews?per_page=100")
    path = "pulls" if not codex else "issues"
    comments = api(f"/{path}/{number}/comments?per_page=100")
    if max(len(reviews), len(comments)) >= 100:
        return "BLOCKED", "incomplete history"
    effective = {}
    for row in reviews:
        if row["state"] in ("CHANGES_REQUESTED", "APPROVED", "DISMISSED"):
            effective[row["user"]["login"]] = row
    if any(row["state"] == "CHANGES_REQUESTED" for row in effective.values()):
        return "BLOCKED", "changes requested"
    if codex:
        result = decision(pr, effective, comments)
        # Codex does not review Dependabot. Exact version updates need none.
        if (result[1] == "Waiting for Codex review" and pr["user"].get("id") == DEPENDABOT
                and version_update(pr, base, api(f"/pulls/{number}/commits?per_page=100"))
                and threads_clear(number, False)):
            return "PASS", pr["html_url"]
        return result
    current = [r for r in reviews if r["commit_id"] == head and
               r["user"]["login"] == "chatgpt-codex-connector[bot]"]
    for item in effective.values():
        user = item["user"]
        if (item["commit_id"] == head and item["state"] == "APPROVED"
                and user["type"] == "User" and user["login"] != pr["user"]["login"]
                and user["login"] == pr["base"]["repo"]["owner"]["login"] and not comments):
            return "PASS", item["html_url"]
    if not current or effective.get("chatgpt-codex-connector[bot]") is not current[-1]:
        return "BLOCKED", "no Codex review bound to this head"
    latest = current[-1]
    if comments:
        return "FAIL", latest["html_url"]
    return ("PASS" if latest["state"] == "APPROVED" else "BLOCKED"), latest["html_url"]


def await_review(number, head, base):
    # The connector often completes shortly after measurement. Reuse the
    # same immutable measurements while waiting for that one decision.
    for attempt in range(13):
        state, detail = review(number, head, base, codex=True)
        transient = detail.startswith(("Waiting for", "Unresolved or unclassified review thread"))
        if state != "BLOCKED" or not transient or attempt == 12:
            return state, detail
        time.sleep(15)


def headline(gates):
    groups = {"Tests and regressions": ("G01", "G02", "G03", "G05"),
              "Offline evaluations": ("G04",), "Security": ("G06",),
              "Review": ("G07",), "Evidence and replay": ("G08",)}
    states = {k[:3]: v for k, v in gates.items()}
    for name, keys in groups.items():
        results = [states.get(k, "BLOCKED") for k in keys]
        yield name, ("FAIL" if "FAIL" in results else "PASS" if set(results) == {"PASS"} else "BLOCKED")


def blocking(r):
    return {name: state for name, state in r["gates"].items()
            if state != ("N/A" if name == "G04 evaluation" and r.get("path") == "docs" else "PASS")}


def review_help(r):
    if r["gates"].get("G07 review") == "PASS":
        return []
    link = f"https://github.com/{r['repo']}/pull/{r['pr']}"
    job = r.get("report_job")
    run = f"https://github.com/{r['repo']}/actions/runs/{r['run']}"
    if job:
        run += f"/job/{job}"
    if any(not k.startswith("G07") for k in blocking(r)):
        return ["", "Address the failing checks below and run all checks on the updated branch."]
    if r["review"] == "stale revision":
        return ["", f"Update [PR #{r['pr']}]({link}) from main and run all checks on the new revision."]
    return [
        "", f"Check [PR #{r['pr']} discussions]({link}) for unresolved findings, including outdated threads.",
        f"After review clears, open [the report]({run}). In the **Jobs** sidebar, click the re-run icon "
        "beside **Test and evaluation evidence**, even if that job is green.",
        "If the head or base changed, update the PR branch and wait for a new run.",
    ]


def render(r):
    lines = r.get("changed_lines", {})
    count = f"{lines.get('hit', 0)}/{lines.get('total', 0)}"
    rows = ["# Quality evidence · report only", "",
            f"**{r['decision']}** · required on this head: **Python tests** and **verified-quality**.",
            "A green report job means the report was generated. Check both required results on the PR.",
            "", f"Base `{r['base']}`  ",
            f"Head `{r['head']}`  ", f"Tested `{r['candidate']}`", "",
            "| Gate | Result |", "|---|---|"]
    docs = r.get("path") == "docs"
    summary = r["gates"].items() if docs else headline(r["gates"])
    rows += [f"| {name} | {state} |" for name, state in summary]
    blocked = [f"{name} ({state})" for name, state in blocking(r).items()]
    if blocked:
        rows += ["", "**Blocking gates** · " + ", ".join(blocked)]
    if r.get("lesson_issue"):
        rows += ["", "Regression evidence · " + r["lesson_issue"]]
    rows += review_help(r)
    if docs:
        ci = f"https://github.com/{r['repo']}/actions/runs/{r['ci']['run']}/attempts/{r['ci']['attempt']}"
        rows += ["", f"Independent review · {r['review']}",
                 f"Documentation only · [Python tests]({ci}) passed {r['counts'][0]['passed']} cases once, "
                 "including governance and historical regressions.",
                 "Both static checks agreed. No executable or evaluation inputs changed. "
                 "Coverage and offline evaluations were not run.",
                 "", "See tests.json for individual outcomes and decision.json for replay evidence."]
        return "\n".join(rows) + "\n"
    rows += ["", f"Independent review · {r['review']}",
             "Owner approval for cost · " + (", ".join(r["scope"].get("cost") or []) or "not needed"),
             "Held under the spending caps · " + (", ".join(r["scope"].get("within_budget") or []) or "nothing flagged"),
             f"Existing harness files changed · {len(r['changed_harness'])}",
             f"New static findings · {sum(map(len, r['new_static'].values()))}",
             "", "## Test comparison", "",
             "| Measure | Base | Candidate |", "|---|---:|---:|"]
    for key in ("passed", "failure", "error", "skipped"):
        rows.append(f"| {key} | " + " | ".join(str(c.get(key, 0)) for c in r["counts"]) + " |")
    rows += ["| Coverage | %.2f%% | %.2f%% |" % tuple(r["coverage"]), "",
             f"Changed executable lines covered · {count} ({lines['status']})",
             f"Previously failing cases now passing · {len(r['red_to_green'])}",
             "", "## Deterministic evaluation", "", "| Measure | Base | Candidate | Gate |", "|---|---:|---:|---|"]
    for name, (a, b, result) in r["metrics"].items():
        rows.append(f"| {name} | {a:.5g} | {b:.5g} | {result} |")
    rows += ["", "## Prior failures replayed", "", "| Origin | Requirement | Invariant | Result |",
             "|---|---|---|---|"]
    for lesson in LESSONS:
        url = f"https://github.com/{r['repo']}/pull/{lesson['pr']}"
        rows.append(f"| [{lesson['id']}]({url}) | {lesson['requirement']} | {lesson['invariant']} | {r['lessons'][lesson['id']]} |")
    history = r["history"]
    rows += ["", "## Carry-forward checks", "", "Archive check · " + history["status"]]
    if history.get("escalate"):
        rows.append("Three distinct failed heads. Stop automated retries and request owner review.")
    for case in history.get("prior_failures", []):
        rows.append(f"- {case['outcome']} · {len(case['runs'])} prior failure(s) · {case['case'][:100]}")
    if r.get("calendar_correction"):
        rows += ["", "Both independent calendar replays passed. Frozen gates and counts follow.",
                 str(r["frozen_gates"]), str(r["frozen_counts"])]
    if r["failed"]:
        rows += ["", "## Cases needing investigation", ""]
        rows.extend("- " + name.partition("[")[0] for name in r["failed"][:20])
    rows += ["", "See decision.json for exact failed cases, contract and fixture changes. "
             "The two measurement files contain individual test outcomes, commands, versions and hashes."]
    return "\n".join(rows) + "\n"


def main():
    env = os.environ
    folder = Path("proof")
    folder.mkdir(exist_ok=True)
    base, head, candidate = (env[k] for k in ("BASE", "HEAD_SHA", "CANDIDATE"))
    inputs = [folder / f"{side}.json" for side in ("base", "candidate")]
    a, b = [json.loads(p.read_text()) for p in inputs]
    number = int(env.get("PR_NUMBER") or 0)
    if any(side.get("path") == "docs" for side in (a, b)):
        from docs_report import assemble

        r, tested = assemble(base, head, candidate, number, a, b, folder, api)
        inputs.append(folder / "tests.json")
        pin = None
    else:
        r = compare(base, head, candidate, a, b)
        tested = b["cases"]
        pin = correction.pair(base, candidate, number, head, a, b)
    if pin:
        frozen = r
        expected = {"G03 tests": "FAIL"} if pin == correction.BOTH else {}
        # Security and review are added below, never taken from a replay.
        errors = {k: v for k, v in frozen["gates"].items()
                  if not k.startswith(("G06", "G07")) and v != "PASS"}
        if errors != expected:
            raise ValueError("Unrelated frozen gate failure")
        a, b = a["calendar_replay"], b["calendar_replay"]
        r = compare(base, head, candidate, a, b)
        tested = b["cases"]
        r.update(calendar_correction=pin, frozen_counts=frozen["counts"],
                 frozen_gates=frozen["gates"], frozen_failed=frozen["failed"])
    repo = env["GITHUB_REPOSITORY"]
    r.update(repo=repo, pr=number, run=env["GITHUB_RUN_ID"], attempt=env["GITHUB_RUN_ATTEMPT"],
             timestamp=datetime.now(timezone.utc).isoformat(), inputs={p.name: digest(p) for p in inputs})
    if env.get("SECURITY_RESULT") == "success":
        r["gates"]["G06 security"] = "PASS"
    elif env.get("SECURITY_RESULT") == "failure":
        r["gates"]["G06 security"] = "FAIL"
    r["review"] = "No independent review attached to this run"
    if number:
        try:
            r["gates"]["G07 review"], r["review"] = await_review(number, head, base)
        except (subprocess.SubprocessError, KeyError, ValueError, TypeError, IndexError):
            r["review"] = "Review metadata unavailable"
    if number and r["gates"]["G07 review"] != "PASS":
        try:
            jobs = api(f"/actions/runs/{r['run']}/jobs?filter=latest&per_page=100")["jobs"]
            job, = [j for j in jobs if j["name"] == "Test and evaluation evidence"
                    and int(j["run_attempt"]) == int(r["attempt"])]
            r["report_job"] = int(job["id"])
        except (subprocess.SubprocessError, KeyError, ValueError, TypeError):
            pass  # An unavailable deep link falls back to the run.
    records = previous()
    # A documentation PR changes no test, so its own cases are also main's.
    elsewhere = unmerged(records, a.get("cases") or tested, number, candidate)
    r["history"] = feedback(records, tested, number, POLICY["max_fix_rounds"], head, r["gates"], elsewhere)
    if r["history"]["status"] != "PASS":
        r["gates"]["G08 evidence"] = "BLOCKED"
    r["decision"] = ("FAIL" if "FAIL" in r["gates"].values() else
                     "BLOCKED" if blocking(r)
                     else "PASS")
    (folder / "decision.json").write_text(json.dumps(r, indent=2, allow_nan=False))
    (folder / "report.md").write_text(render(r))


if __name__ == "__main__":
    main()
