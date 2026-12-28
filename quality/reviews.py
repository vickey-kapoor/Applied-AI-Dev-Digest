"""Read structured GitHub decisions. Never interpret arbitrary comment prose."""
import json
import os
import re
import subprocess
import tempfile

from measure import git
from pins import bumps_only

BOT = "chatgpt-codex-connector[bot]"
SUMMARY = "<!-- codex-pull-request-review-summary -->"
DEPENDABOT = 49699333


LEDGER = "quality/lessons.json"


def appended(base, ours, main):
    """Main's lesson ledger, then the rows this branch added after the shared ones.

    Both sides may only append. Anything else returns None and needs a person.
    """
    def rows(text):
        return text.rstrip().removesuffix("]").rstrip()

    shared, own, theirs = rows(base), rows(ours), rows(main)
    if not (own.startswith(shared + ",") and theirs.startswith(shared + ",")):
        return None
    text = theirs + own[len(shared):] + "\n]\n"
    try:
        old, mine, new, merged = (json.loads(part) for part in (base, ours, main, text))
        ids = [row["id"] for row in merged]
    except (ValueError, TypeError, KeyError):
        return None
    exact = mine[:len(old)] == new[:len(old)] == old and merged == new + mine[len(old):]
    return text if exact and len(ids) == len(set(ids)) else None


def merged_tree(ours, main):
    """The one tree that merging main into this branch may produce, or None.

    Two branches that each add a lesson always conflict in the ledger. That
    conflict has a single answer, so it needs no person and changes no decision.
    """
    merge = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", ours, main],
                           capture_output=True, text=True, timeout=60)
    tree, *conflicts = merge.stdout.split("\n\n")[0].splitlines() or [""]
    if merge.returncode == 0:
        return tree
    bases = git("merge-base", "--all", ours, main).split()
    if merge.returncode != 1 or conflicts != [LEDGER] or len(bases) != 1:
        return None
    text = appended(*(git("show", f"{side}:{LEDGER}") for side in (bases[0], ours, main)))
    if text is None:
        return None
    with tempfile.TemporaryDirectory() as folder:
        def write(*args, **options):
            return subprocess.check_output(["git", *args], text=True, timeout=60, env={
                **os.environ, "GIT_INDEX_FILE": os.path.join(folder, "index")}, **options).strip()

        blob = write("hash-object", "-w", "--stdin", input=text)
        write("read-tree", tree)
        write("update-index", "--cacheinfo", f"100644,{blob},{LEDGER}")
        return write("write-tree")


def lineage(head):
    """This head, then earlier heads that differ only by an exact merge of main.

    A decision on an earlier one still covers every line the PR changes.
    """
    heads = [head]
    try:
        while len(heads) < 30:
            parents = git("rev-list", "--parents", "-n1", heads[-1]).split()[1:]
            if len(parents) != 2:
                break
            git("merge-base", "--is-ancestor", parents[1], "origin/main")
            if merged_tree(*parents) != git("rev-parse", heads[-1] + "^{tree}"):
                break
            heads.append(parents[0])
    except (subprocess.SubprocessError, OSError, IndexError):
        pass  # Missing history proves nothing about earlier heads.
    return heads


def version_update(pr, base, commits):
    """Dependabot's own signed commits, changing nothing except pinned versions."""
    user, heads = pr["user"], lineage(pr["head"]["sha"])
    own = [row for row in commits if row["sha"] not in heads[:-1]]
    return (user["type"] == "Bot" and user["id"] == DEPENDABOT and 0 < len(own) <= len(commits) < 100
            and all((row["author"] or {}).get("id") == DEPENDABOT
                    and row["commit"]["verification"]["verified"] is True for row in own)
            and bumps_only(git("diff", "--no-renames", "--no-ext-diff", "-U0", f"{base}...{heads[0]}")))


def threads_clear(number, unresolved, blockers=None):
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    query = """query($owner:String!,$name:String!,$pr:Int!){
      repository(owner:$owner,name:$name){pullRequest(number:$pr){
        reviewThreads(first:100){pageInfo{hasNextPage}
          nodes{isResolved isOutdated comments(first:1){nodes{body databaseId}}}}
      }}
    }"""
    data = json.loads(subprocess.check_output([
        "gh", "api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner,
        "-f", "name=" + name, "-F", f"pr={int(number)}"], timeout=30))
    threads = data["data"]["repository"]["pullRequest"]["reviewThreads"]
    if data.get("errors") or threads["pageInfo"]["hasNextPage"]:
        return False
    clear = True
    for thread in threads["nodes"]:
        if not thread["isResolved"]:
            body = thread["comments"]["nodes"][0]["body"]
            if not re.match(r"^\*\*<sub><sub>!\[P[23] Badge\]", body) or re.search(r"\bP[01]\b", body):
                clear = False
                ident = thread["comments"]["nodes"][0].get("databaseId")
                if blockers is not None and type(ident) is int and ident > 0:
                    label = "Outdated thread" if thread.get("isOutdated") else "Open thread"
                    blockers.append(f"[{label}](https://github.com/{owner}/{name}/pull/{number}#discussion_r{ident})")
    return clear and (bool(threads["nodes"]) or not unresolved)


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
    if (state.get("commit_sha") != head and state.get("commit_sha") not in lineage(head)) or state.get("status") != "completed":
        return "BLOCKED", "Waiting for current Codex review"
    bot = effective.get(BOT, {})
    if bot.get("state") == "DISMISSED" and bot["commit_id"] in (head, state["commit_sha"]):
        return "BLOCKED", "Review dismissed"
    if type(state.get("has_unresolved_findings")) is not bool:
        return "BLOCKED", "Incomplete review"
    blockers = []
    if not threads_clear(pr["number"], state["has_unresolved_findings"], blockers):
        detail = "Unresolved or unclassified review thread"
        return "BLOCKED", " · ".join([detail, *blockers])
    return "PASS", summary["html_url"]
