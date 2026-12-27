"""Conservative documentation scope shared by the PR and trusted archive jobs."""

import re
import subprocess
import unicodedata
from pathlib import PurePosixPath

SHA = re.compile("[0-9a-f]{40}")
MARKDOWN = re.compile(
    r"README\.md|docs/(?:[a-zA-Z0-9][a-zA-Z0-9_-]*/)*[a-zA-Z0-9][a-zA-Z0-9_-]*\.md"
)
# tests/test_model_budget.py reads EDITORIAL_V2.md. Also keep instruction
# files and GitHub community defaults / templates on the normal path.
SPECIAL = {
    "editorial_v2",
    "agents",
    "claude",
    "gemini",
    "copilot-instructions",
    "pull_request_template",
    "issue_template",
    "contributing",
    "code_of_conduct",
    "support",
    "security",
}
UNKNOWN = (ValueError, TypeError, AttributeError, OSError, subprocess.SubprocessError)


def _tree(revision, git):
    # Include directories so an empty tree or case alias cannot hide in the diff.
    listing = git("ls-tree", "--full-tree", "-r", "-t", "-z", revision)
    entries = {}
    aliases = set()
    if not listing.endswith("\0"):
        raise ValueError("Incomplete tree")
    for entry in listing[:-1].split("\0"):
        metadata, path = entry.split("\t", 1)
        mode, kind, oid = metadata.split(" ")
        normalized = unicodedata.normalize("NFKC", path).casefold()
        alias = "/".join(part.rstrip(". ") for part in normalized.split("/"))
        if not path or alias in aliases or not SHA.fullmatch(oid):
            raise ValueError("Ambiguous tree")
        aliases.add(alias)
        entries[path] = (mode, kind, oid)
    return entries


def _text(oid, git):
    # Bound work before decoding any blob. The caller only passes Markdown IDs.
    if not 0 < int(git("cat-file", "-s", oid)) <= 1_048_576:
        return False
    # The shared git() helper strips outer whitespace, including controls.
    body = subprocess.check_output(["git", "cat-file", "blob", oid]).decode("utf-8")
    return bool(body.strip()) and all(ch in "\n\r\t" or ch.isprintable() for ch in body)


def docs_paths(base, head, git):
    """Prove the complete diff. Callers must independently bind the merge."""
    try:
        if not SHA.fullmatch(base) or not SHA.fullmatch(head) or base == head:
            return False
        if git("merge-base", base, head) != base:
            return False
        before, after = _tree(base, git), _tree(head, git)
        if before.keys() - after.keys():
            return False
        changed = {p for p in after if before.get(p) != after[p]}
        files = {p for p in changed if after[p][1] == "blob"}
        if not 0 < len(files) <= 32:
            return False
        blobs = set()
        directories = set()
        for path in files:
            if not MARKDOWN.fullmatch(path):
                return False
            doc = PurePosixPath(path)
            if SPECIAL.intersection(part.lower() for part in doc.with_suffix("").parts):
                return False
            directories.update(str(p) for p in doc.parents if p != PurePosixPath("."))
            for tree in (before, after):
                if path in tree:
                    mode, kind, oid = tree[path]
                    if (mode, kind) != ("100644", "blob"):
                        return False
                    blobs.add(oid)
        if changed - files != directories:
            return False
        for path in directories:
            for tree in (before, after):
                if path in tree and tree[path][:2] != ("040000", "tree"):
                    return False
        return all(_text(oid, git) for oid in blobs)
    except UNKNOWN:
        return False


def docs_only(base, head, candidate, git):
    """The trusted caller supplies current PR/base SHAs, never a scope claim."""
    try:
        if not all(SHA.fullmatch(sha) for sha in (base, head, candidate)):
            return False
        tree = git("rev-parse", f"{head}^{{tree}}")
        merge = git("show", "-s", "--format=%H %P %T", candidate)
        if not SHA.fullmatch(tree) or merge != f"{candidate} {base} {head} {tree}":
            return False
        return docs_paths(base, head, git)
    except UNKNOWN:
        return False
