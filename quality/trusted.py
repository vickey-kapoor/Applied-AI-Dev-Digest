"""How an approval is read: git, GitHub, and which heads one decision covers.

Kept apart from the merge rules, so that only these files need the owner.
"""
import json
import os
import subprocess
import tempfile

LEDGER = "quality/lessons.json"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def api(path):
    result = subprocess.run(["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + path],
                            timeout=30, capture_output=True, check=True)
    return json.loads(result.stdout)


def dispatch(repo, name, body):
    subprocess.run(["gh", "api", "--input", "-", f"repos/{repo}/actions/workflows/{name}/dispatches"],
                   input=json.dumps(body).encode(), check=True, capture_output=True, timeout=30)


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
