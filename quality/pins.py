"""Recognize version-only updates. Never pass PR-supplied directives to pip."""
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

FILES = ("requirements.txt", "quality/tools.txt")
PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==[0-9][A-Za-z0-9.]*")
USES = re.compile(r"\s*(?:- )?uses: ([\w.-]+/[\w./-]+)@[0-9a-f]{40}(?:\s+# v?[\w.]+)?")


def pinned(text):
    """Every requirement is one exact version, with no options, URLs or markers."""
    names = []
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            match = PIN.fullmatch(line.strip())
            if not match:
                raise ValueError("Requirements must be exact name==version pins")
            names.append(match[1].lower().replace("_", "-"))
    if not names or len(names) != len(set(names)):
        raise ValueError("Empty or repeated requirements")
    return names


def changes(diff):
    """Yield (path, sign, text) for each line of a zero-context diff."""
    path = body = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path, body = line.rpartition(" b/")[2], False
        elif line.startswith("@@ "):
            body = True
        elif body and line[:1] in "+-":
            yield path, line[0], line[1:]


def workflow(path):
    return path.startswith(".github/workflows/")


def bump(path, text):
    """The dependency a pin line names, whatever its version."""
    match = USES.fullmatch(text) if workflow(path) else PIN.fullmatch(text) if path in FILES else None
    return match and match[1]


def bumps_only(diff):
    """True when existing dependencies change version and nothing else changes."""
    names = {"+": Counter(), "-": Counter()}
    for path, sign, text in changes(diff):
        name = bump(path, text)
        if not name:
            return False
        names[sign][path, name] += 1
    return bool(names["+"]) and names["+"] == names["-"]


def resolved(report):
    """The full dependency graph from a pip installation report."""
    rows = [row["metadata"] for row in report["install"]]
    if not rows:
        raise ValueError("Nothing was resolved")
    return "".join(sorted(f"{row['name']}=={row['version']}\n" for row in rows))


def main():
    if sys.argv[1] == "--resolved":
        source, target = map(Path, sys.argv[2:])
        target.write_text(resolved(json.loads(source.read_text())))
        return
    revision, folder = sys.argv[1:]
    for path in FILES:
        text = subprocess.check_output(["git", "show", f"{revision}:{path}"], text=True)
        pinned(text)
        (Path(folder) / Path(path).name).write_text(text)


if __name__ == "__main__":
    main()
