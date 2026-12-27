"""Prove narrow formatting exceptions from both Git blobs, never from PR claims."""

import ast
import json
import re
import subprocess
import sys

_SYSTEM_PYTHON = "/usr/bin/python3"
_MAX_BYTES = 256 * 1024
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


def _runner_lines(source):
    # Only inspect nodes. No constructors, tags or alias expansion from a PR.
    import yaml

    # Source marks must agree with the byte-for-byte checks below.
    if any(ch in source for ch in "\r\x85\u2028\u2029"):
        raise ValueError("Ambiguous workflow line breaks")

    def mapping(node):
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

    try:
        if any(
            isinstance(t, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken))
            for t in yaml.scan(source, Loader=yaml.BaseLoader)
        ):
            raise ValueError("Only plain workflows can be compared")
        root = yaml.compose(source, Loader=yaml.BaseLoader)
        jobs = mapping(mapping(root).get("jobs"))
        lines = set()
        for job in jobs.values():
            runner = mapping(job).get("runs-on")
            if isinstance(runner, yaml.ScalarNode) and runner.value == "ubuntu-latest":
                lines.add(runner.start_mark.line)
        return lines
    except yaml.YAMLError as error:
        raise ValueError("Unrecognized workflow") from error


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


def equivalent(base, head, path, git):
    """Keep the original spending decision unless equivalence is proven."""
    if not re.fullmatch(r"[\w./-]+", path, re.ASCII):
        return False
    try:
        before, after = (_source(ref, path, git) for ref in (base, head))
        if path.startswith(".github/workflows/"):
            try:
                return _runner_comments(before, after)
            except ImportError:
                # The Ubuntu controller may run outside the tools environment.
                # Pass only data to this trusted file in isolated system Python.
                return (
                    subprocess.check_output(
                        [_SYSTEM_PYTHON, "-I", __file__],
                        input=json.dumps([before, after]).encode(),
                        env={},
                        stderr=subprocess.DEVNULL,
                        timeout=4,
                    )
                    == b"verified\n"
                )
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


if __name__ == "__main__":
    if _runner_comments(*json.load(sys.stdin)):
        print("verified")
