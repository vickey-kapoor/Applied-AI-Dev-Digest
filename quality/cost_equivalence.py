"""Prove narrow formatting exceptions from both Git blobs, never from PR claims."""

import ast
import json
import re
import subprocess
import sys

_SYSTEM_PYTHON = "/usr/bin/python3"
_MAX_BYTES = 256 * 1024
# A key, or a way to receive one without naming it.
_PAID = re.compile(r"API_KEY|OPENAI|ANTHROPIC|\binherit\b|\bsecrets\b(?!\.\w)", re.I)
_SHARED = re.compile(r"artifact|cache", re.I)
_RUNNER = re.compile(r" +runs-on: +ubuntu-latest(?: +#[ -~]*)? *")


def _source(ref, path, git):
    # measure.git strips whitespace. Read the exact object so indentation,
    # encoding and newlines in strings survive the comparison.
    entry = git("ls-tree", "-l", ref, "--", path)
    match = re.fullmatch(
        r"100644 blob ([a-f0-9]{40}) +(\d+)\t" + re.escape(path), entry
    )
    if not match or int(match[2]) > _MAX_BYTES:
        raise ValueError("Need two bounded regular files")
    return subprocess.check_output(["git", "cat-file", "blob", match[1]]).decode(
        "utf-8"
    )


def _syntax(source):
    # Do not interpret PR-controlled codecs. Keep strings, docstrings, argument
    # order, type comments and all executable syntax in the comparison.
    if any(
        re.match(r"^[ \t\f]*#.*?coding[:=]", line) for line in source.split("\n", 2)[:2]
    ):
        raise ValueError("Explicit source encoding")
    tree = ast.parse(source, type_comments=True)
    compile(tree, "<cost review>", "exec", dont_inherit=True)  # Validate, never run.
    return ast.dump(tree, include_attributes=False)


def _mapping(node):
    import yaml

    if not isinstance(node, yaml.MappingNode):
        raise ValueError("Expected a mapping")
    pairs = {}
    for key, value in node.value:
        if (
            not isinstance(key, yaml.ScalarNode)
            or key.value in pairs
            or key.value == "<<"
        ):
            raise ValueError("Ambiguous workflow keys")
        pairs[key.value] = value
    return pairs


def _workflow(source):
    # Only inspect nodes. No constructors, tags or alias expansion from a PR.
    import yaml

    # Source marks must agree with the byte-for-byte checks below.
    if any(ch in source for ch in "\r\x85\u2028\u2029"):
        raise ValueError("Ambiguous workflow line breaks")
    try:
        if any(
            isinstance(t, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken))
            for t in yaml.scan(source, Loader=yaml.BaseLoader)
        ):
            raise ValueError("Only plain workflows can be compared")
        root = _mapping(yaml.compose(source, Loader=yaml.BaseLoader))
        return root, {k: _mapping(v) for k, v in _mapping(root.get("jobs")).items()}
    except yaml.YAMLError as error:
        raise ValueError("Unrecognized workflow") from error


def _runner_lines(source):
    import yaml

    lines = set()
    for job in _workflow(source)[1].values():
        runner = job.get("runs-on")
        if isinstance(runner, yaml.ScalarNode) and runner.value == "ubuntu-latest":
            lines.add(runner.start_mark.line)
    return lines


def _plain(value):
    """One comparable value for a node. Quotes can change a scalar's type."""
    import yaml

    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, yaml.MappingNode):
        return _plain(_mapping(value))
    if isinstance(value, yaml.SequenceNode):
        return [_plain(item) for item in value.value]
    return (value.value, value.style in ("'", '"'))


def _paid_part(source):
    """A workflow without the jobs that can neither hold nor feed a paid key."""
    root, jobs = _workflow(source)
    top = _plain({key: value for key, value in root.items() if key != "jobs"})
    jobs = _plain(jobs)
    if _PAID.search(str(top)):
        return top, jobs
    paid = [
        name for name, job in jobs.items() if "uses" in job or _PAID.search(str(job))
    ]
    kept = {}
    while paid:
        name = paid.pop()
        if name in kept:
            continue
        kept[name] = jobs[name]
        if _SHARED.search(str(jobs[name])):
            return top, jobs  # Files can arrive from a job that it does not name.
        needs = jobs[name].get("needs", [])
        paid += [need for need, _ in (needs if isinstance(needs, list) else [needs])]
    return top, kept


def _paid_jobs_same(before, after):
    return _paid_part(before) == _paid_part(after)


def _runner_comments(before, after):
    # Compare every other byte, including shell scripts, environment variables
    # and expressions. A line resembling runs-on inside a scalar is never a key.
    old, new = before.split("\n"), after.split("\n")
    if len(old) != len(new):
        return False
    changed = {i for i, line in enumerate(old) if line != new[i]}
    return (
        bool(changed)
        and all(_RUNNER.fullmatch(lines[i]) for i in changed for lines in (old, new))
        and all(
            old[i].partition("#")[0].rstrip() == new[i].partition("#")[0].rstrip()
            for i in changed
        )
        and changed <= _runner_lines(before) & _runner_lines(after)
    )


def _workflows(check, before, after):
    """Run one comparison where PyYAML is installed."""
    try:
        return _CHECKS[check](before, after)
    except ImportError:
        # The Ubuntu controller may run outside the tools environment.
        # Pass only data to this trusted file in isolated system Python.
        reply = subprocess.check_output(
            [_SYSTEM_PYTHON, "-I", __file__],
            input=json.dumps([check, before, after]).encode(),
            env={},
            stderr=subprocess.DEVNULL,
            timeout=4,
        )
        return reply == b"verified\n"


def equivalent(base, head, path, git):
    """Keep the original spending decision unless equivalence is proven."""
    return _proven("runner", base, head, path, git)


def paid_jobs_same(base, head, path, git):
    """Whether every job that can use or affect a paid key is unchanged."""
    return path.startswith(".github/workflows/") and _proven(
        "paid", base, head, path, git
    )


def _proven(check, base, head, path, git):
    if not re.fullmatch(r"[\w./-]+", path, re.ASCII):
        return False
    try:
        before, after = (_source(ref, path, git) for ref in (base, head))
        if path.startswith(".github/workflows/"):
            return _workflows(check, before, after)
        return path.endswith(".py") and _syntax(before) == _syntax(after)
    except (
        ImportError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        SyntaxError,
        OverflowError,
        RecursionError,
    ):
        return False


_CHECKS = {"runner": _runner_comments, "paid": _paid_jobs_same}


if __name__ == "__main__":
    chosen, *sources = json.load(sys.stdin)
    if _CHECKS[chosen](*sources):
        print("verified")
