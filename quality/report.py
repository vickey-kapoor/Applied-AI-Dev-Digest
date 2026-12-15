"""Render advisory evidence. Never grant a merge or execute artifacts."""
import json
import os
from pathlib import Path
import subprocess
from datetime import datetime, timezone

from compare import compare
from measure import digest
from plan import LESSONS


def api(path):
    result = subprocess.run(["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + path],
                            timeout=30, capture_output=True, check=True)
    return json.loads(result.stdout)


def review(number, head, base):
    # A reaction has no reliable reviewed SHA. Require explicit head-bound evidence.
    pr = api(f"/pulls/{number}")
    if pr["head"]["sha"] != head or pr["base"]["sha"] != base or pr["state"] != "open":
        return "BLOCKED", "stale revision"
    reviews = api(f"/pulls/{number}/reviews?per_page=100")
    comments = api(f"/pulls/{number}/comments?per_page=100")
    if max(len(reviews), len(comments)) >= 100:
        return "BLOCKED", "incomplete history"
    if any(r["state"] == "CHANGES_REQUESTED" for r in reviews):
        return "BLOCKED", "changes requested"
    current = [r for r in reviews if r["commit_id"] == head and
               r["user"]["login"] == "chatgpt-codex-connector[bot]"]
    if not current:
        return "BLOCKED", "no Codex review bound to this head"
    latest = current[-1]
    if any(c["pull_request_review_id"] == latest["id"] for c in comments):
        return "FAIL", latest["html_url"]
    return ("PASS" if latest["state"] == "APPROVED" else "BLOCKED"), latest["html_url"]


def render(r):
    rows = ["# Quality evidence · report only", "",
            f"**{r['decision']}** · automatic merge disabled",
            "", f"Base `{r['base']}`  ",
            f"Head `{r['head']}`  ", f"Tested `{r['candidate']}`", "",
            "| Gate | Result |", "|---|---|"]
    rows += [f"| {name} | {state} |" for name, state in r["gates"].items()]
    rows += ["", f"Independent review · {r['review']}",
             f"Owner review required · {r['scope']['owner_review']}",
             f"Existing harness files changed · {len(r['changed_harness'])}",
             f"New static findings · {sum(map(len, r['new_static'].values()))}",
             "", "## Test comparison", "",
             "| Measure | Base | Candidate |", "|---|---:|---:|"]
    for key in ("passed", "failure", "error", "skipped"):
        rows.append(f"| {key} | " + " | ".join(str(c.get(key, 0)) for c in r["counts"]) + " |")
    rows += ["| Coverage | %.2f%% | %.2f%% |" % tuple(r["coverage"]), "",
             f"Changed executable lines · {r['changed_lines']}",
             f"Assertions now passing · {len(r['red_to_green'])}",
             "", "## Deterministic evaluation", "", "| Measure | Base | Candidate | Gate |", "|---|---:|---:|---|"]
    for name, (a, b, result) in r["metrics"].items():
        rows.append(f"| {name} | {a:.5g} | {b:.5g} | {result} |")
    rows += ["", "## Prior failures replayed", "", "| Origin | Requirement | Invariant | Result |",
             "|---|---|---|---|"]
    for lesson in LESSONS:
        url = f"https://github.com/{r['repo']}/pull/{lesson['pr']}"
        rows.append(f"| [{lesson['id']}]({url}) | {lesson['requirement']} | {lesson['invariant']} | {r['lessons'][lesson['id']]} |")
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
    r = compare(base, head, candidate, a, b)
    number = int(env.get("PR_NUMBER") or 0)
    repo = env["GITHUB_REPOSITORY"]
    r.update(repo=repo, pr=number, run=env["GITHUB_RUN_ID"], attempt=env["GITHUB_RUN_ATTEMPT"],
             timestamp=datetime.now(timezone.utc).isoformat(), inputs={p.name: digest(p) for p in inputs})
    r["review"] = "No independent review attached to this run"
    if number:
        try:
            r["gates"]["G07 review"], r["review"] = review(number, head, base)
        except (subprocess.SubprocessError, KeyError, ValueError):
            r["review"] = "Review metadata unavailable"
    r["decision"] = ("FAIL" if "FAIL" in r["gates"].values() else
                     "BLOCKED" if set(r["gates"].values()) != {"PASS"} or r["scope"]["owner_review"]
                     else "PASS")
    (folder / "decision.json").write_text(json.dumps(r, indent=2, allow_nan=False))
    (folder / "report.md").write_text(render(r))


if __name__ == "__main__":
    main()
