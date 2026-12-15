"""Read structured GitHub decisions. Never interpret arbitrary comment prose."""
import json
import os
import re
import subprocess

BOT = "chatgpt-codex-connector[bot]"
SUMMARY = "<!-- codex-pull-request-review-summary -->"


def threads_clear(number, unresolved):
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    query = """query($owner:String!,$name:String!,$pr:Int!){
      repository(owner:$owner,name:$name){pullRequest(number:$pr){
        reviewThreads(first:100){pageInfo{hasNextPage}
          nodes{isResolved comments(first:1){nodes{body}}}}
      }}
    }"""
    data = json.loads(subprocess.check_output([
        "gh", "api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner,
        "-f", "name=" + name, "-F", f"pr={int(number)}"], timeout=30))
    threads = data["data"]["repository"]["pullRequest"]["reviewThreads"]
    if data.get("errors") or threads["pageInfo"]["hasNextPage"]:
        return False
    minor = False
    for thread in threads["nodes"]:
        if not thread["isResolved"]:
            minor = True
            body = thread["comments"]["nodes"][0]["body"]
            if not re.match(r"^\*\*<sub><sub>!\[P[23] Badge\]", body) or re.search(r"\bP[01]\b", body):
                return False
    return minor or not unresolved


def decision(pr, effective, messages):
    head = pr["head"]["sha"]
    summary = None
    for item in sorted(messages, key=lambda x: (x["updated_at"], x["id"])):
        user, body = item["user"], item["body"] or ""
        if (user["login"] == BOT and user["type"] == "Bot" and user["id"] == 199175422
                and body.startswith(SUMMARY)):
            summary = item
    if not summary:
        return "BLOCKED", "Waiting for Codex review"
    match = re.search(r"^<!-- codex-review-state:v1 (.+) -->$", summary["body"], re.M)
    state = json.loads(match[1])["code_review"] if match else {}
    if state.get("commit_sha") != head or state.get("status") != "completed":
        return "BLOCKED", "Waiting for current Codex review"
    bot = effective.get(BOT, {})
    if bot.get("state") == "DISMISSED" and bot["commit_id"] == head:
        return "BLOCKED", "Review dismissed"
    if type(state.get("has_unresolved_findings")) is not bool:
        return "BLOCKED", "Incomplete review"
    if not threads_clear(pr["number"], state["has_unresolved_findings"]):
        return "BLOCKED", "Unresolved or unclassified review thread"
    return "PASS", summary["html_url"]
