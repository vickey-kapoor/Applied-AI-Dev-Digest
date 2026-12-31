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
# What may change without the owner in a job that sits beside a paid one. A script,
# an action or a token could erase the spending record or start a paid workflow.
_ENV = re.compile(
    r"(KV_REST_API_URL|KV_REST_API_TOKEN|TELEGRAM_\w+)=\$\{\{ secrets\.\1 \}\}|"
    r"(?:DIGEST|DELIVERY)_\w+=(?:[\w .-]*|\$\{\{ (?:vars|steps)\.[\w.]+ \}\})"
)
_JOB_KEYS = {"name", "if", "needs", "timeout-minutes"}
_STEP_KEYS = {"name", "id", "if", "env", "timeout-minutes", "continue-on-error"}
_ACTION = re.compile(r"actions/(?:checkout|setup-python)@[0-9a-f]{40}")
_ACTION_WITH = re.compile(
    r"ref=refs/heads/main|fetch-depth=\d+|persist-credentials=false|python-version=[\d.]+"
)
_COMMAND = re.compile(
    r"python3? -m pip install -r requirements\.txt|"
    r"(?:timeout \d+ )?python3? -m (src(?:\.\w+)+)(?: [\w-]+)*(?: \|\| echo '[\w .,-]*')?"
)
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


def _set(step, key):
    """The `name=value` pairs of a step's plain mapping."""
    pairs = step.get(key, {})
    if not isinstance(pairs, dict) or not all(
        isinstance(value, tuple) for value in pairs.values()
    ):
        raise ValueError("Expected plain settings")
    return [f"{name}={value}" for name, (value, _) in pairs.items()]


def _started_modules(before, after, top):
    """The application modules that a changed job newly starts.

    Raises when the job gains anything else, such as a script, another action, a
    token, other code or a setting that changes how a command runs.
    """
    rights = after.get("permissions", top.get("permissions"))
    if not isinstance(rights, dict) or rights.get("actions", ("none", False))[
        0
    ] not in (
        "none",
        "read",
    ):
        raise ValueError("The job may start other workflows")
    if before is None:
        before = {"runs-on": ("ubuntu-latest", False), "steps": []}
    fixed = [
        {k: v for k, v in job.items() if k not in _JOB_KEYS | {"steps"}}
        for job in (before, after)
    ]
    if fixed[0] != fixed[1]:
        raise ValueError("The job itself changed")
    modules = set()
    for step in after["steps"]:
        if step in before["steps"]:
            continue
        if not all(_ENV.fullmatch(pair) for pair in _set(step, "env")):
            raise ValueError("Unknown setting")
        extra = set(step) - _STEP_KEYS
        if extra == {"run"}:
            for line in step["run"][0].strip().split("\n"):
                command = _COMMAND.fullmatch(line.strip())
                if not command:
                    raise ValueError("Unknown command")
                modules |= {command[1]} - {None}
        elif extra in ({"uses"}, {"uses", "with"}):
            settings = _set(step, "with")
            if (
                not _ACTION.fullmatch(step["uses"][0])
                or not all(map(_ACTION_WITH.fullmatch, settings))
                or "checkout" in step["uses"][0]
                and not {"ref=refs/heads/main", "persist-credentials=false"}
                <= set(settings)
            ):
                raise ValueError("Unknown action")
        else:
            raise ValueError("Unknown step")
    return modules


def _free_jobs(before, after):
    """Modules to inspect when every job that can use a paid key is unchanged."""
    if _paid_part(before) != _paid_part(after):
        return False
    old, new = (_plain(_workflow(source)[1]) for source in (before, after))
    top = _paid_part(after)[0]
    modules = set()
    for name, job in new.items():
        if job != old.get(name):
            modules |= _started_modules(old.get(name), job, top)
    return sorted(modules)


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
        return json.loads(reply)


def _sound(path):
    return re.fullmatch(r"[\w./-]+", path, re.ASCII)


_UNPROVEN = (
    ImportError,
    KeyError,
    OSError,
    RecursionError,
    SyntaxError,
    TypeError,
    UnicodeError,
    ValueError,
    subprocess.SubprocessError,
)


def equivalent(base, head, path, git):
    """Keep the original spending decision unless equivalence is proven."""
    if not _sound(path):
        return False
    try:
        before, after = (_source(ref, path, git) for ref in (base, head))
        if path.startswith(".github/workflows/"):
            return _workflows("runner", before, after) is True
        return path.endswith(".py") and _syntax(before) == _syntax(after)
    except _UNPROVEN:
        return False


def paid_jobs_same(base, head, path, git):
    """Whether no change to a workflow can use a paid key or erase the record."""
    from within_budget import keeps_record

    if not (_sound(path) and path.startswith(".github/workflows/")):
        return False
    try:
        modules = _workflows("paid", *(_source(ref, path, git) for ref in (base, head)))
        return isinstance(modules, list) and (
            not modules or keeps_record(modules, head, git)
        )
    except _UNPROVEN:
        return False


_CHECKS = {"runner": _runner_comments, "paid": _free_jobs}


if __name__ == "__main__":
    chosen, *sources = json.load(sys.stdin)
    print(json.dumps(_CHECKS[chosen](*sources)))
