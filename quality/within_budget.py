"""Show that a flagged change cannot pass the spending caps. Never trust the PR's claims.

`src/model_budget.py` refuses any request that could pass the caps the owner
approved. So a change that only alters what is sent through that meter cannot
raise spending above them. This module proves "only through the meter" from
both Git trees. Anything it cannot prove stays with the owner.
"""

import ast
import re
from functools import lru_cache

from pins import changes

# The meter and the one module that hands clients to it.
METER = "src.model_budget"
SEAM = "src.editorial_v2"
SEAM_PATH = "src/editorial_v2.py"
# Defines call_json, and is itself a cost control. Its users are the callers.
SENDER = "src.openai_call"
# The only values in the seam that may change on their own.
SEAM_SIZES = {"ASSESSMENT_LIMIT", "ASSESSMENT_BATCH_SIZE"}
HOSTS = re.compile(r"api\.(?:openai|anthropic)\.com")
PAID_CALL = re.compile(
    r"\bcall_json\b|chat\.completions|\bresponses\.create|\bmessages\.create|"
    + HOSTS.pattern
)
# A line with any of these can open, pay for or unmeter a call. Sizes, prompt
# text, token ceilings and attempts cannot: the meter prices each request.
UNPROVABLE = re.compile(
    r"openai|anthropic|API_KEY|BUDGET|budget|ModelBudget|max_retries|call_json|completions|"
    r"confirm.paid|\bsummarize_release\b|\brank_\w+\(|kv_client|KV_REST|"
    r"\bgpt-|__import__|importlib|getattr|setattr|globals|\bexec\(|\beval\(|sys\.modules",
    re.IGNORECASE,
)


def _module(path):
    name = path.removesuffix(".py").replace("/", ".")
    return name.removesuffix(".__init__")


def _sources(ref, git):
    places = ("src", "main.py", "preview.py", "evals")
    listed = git("ls-tree", "-r", "--name-only", ref, "--", *places)
    return {
        _module(path): git("show", f"{ref}:{path}")
        for path in listed.splitlines()
        if path.endswith(".py")
    }


def _imports(name, tree, package, modules):
    """Every project module this one loads, including the parent packages."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = name.split(".")
                parts = parts[: len(parts) - node.level + package]
                base = ".".join([*parts, *filter(None, [node.module])])
            names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        else:
            continue
        for target in names:
            parts = target.split(".")
            found.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    return (found & modules) - {name}


def _opens_client(tree, source):
    """Whether a module could create a paid client. A type annotation cannot."""
    if HOSTS.search(source) or re.search(r"__import__|importlib", source):
        return True
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name.split(".")[0] in ("openai", "anthropic") for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in (
            "openai",
            "anthropic",
        ):
            names.update(
                a.asname or a.name for a in node.names if not a.name.endswith("Error")
            )
    if "*" in names:
        return True
    harmless = set()
    for node in ast.walk(tree):
        inert = [getattr(node, "annotation", None), getattr(node, "returns", None)]
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "isinstance"
        ):
            inert += node.args[1:]
        for part in filter(None, inert):
            harmless.update(id(child) for child in ast.walk(part))
    return any(
        isinstance(node, ast.Name) and node.id in names and id(node) not in harmless
        for node in ast.walk(tree)
    )


def _reach(start, edges, stop=()):
    seen, queue = set(start), list(start)
    while queue:
        for name in edges.get(queue.pop(), ()):
            if name not in seen and name not in stop:
                seen.add(name)
                queue.append(name)
    return seen


@lru_cache(maxsize=8)  # Callers pass immutable object names.
def survey(ref, git):
    """Modules that pay without the meter, and every module that can affect them."""
    sources = _sources(ref, git)
    if METER not in sources or SEAM not in sources:
        raise ValueError("No spending meter")
    modules = set(sources)
    trees = {name: ast.parse(source) for name, source in sources.items()}
    packages = {
        name
        for name in modules
        if any(other.startswith(name + ".") for other in modules)
    }
    imports = {
        name: _imports(name, tree, name in packages, modules)
        for name, tree in trees.items()
    }
    callers = {name for name, source in sources.items() if PAID_CALL.search(source)} - {
        SENDER
    }
    meter = {METER, SEAM}
    openers = {name for name in modules if _opens_client(trees[name], sources[name])}
    # Whoever can reach both a client and a paid call around the seam can join
    # them, wherever the client is made. The program that loads both always can.
    unmetered = set()
    for name in modules - meter:
        around = _reach([name], imports, stop=meter)
        if around & openers and around & callers:
            unmetered.add(name)
    users = {}
    for name, loaded in imports.items():
        for other in loaded:
            users.setdefault(other, set()).add(name)
    # Callers choose what an unmetered call receives, so all they load counts too.
    exposed = _reach(_reach(unmetered, users), imports)
    return unmetered, exposed


def _seam(source):
    """The seam's code with its two sizes blanked out."""
    tree = ast.parse(source)
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in SEAM_SIZES
            and isinstance(node.value, ast.Constant)
            and type(node.value.value) is int
            and node.value.value > 0
        ):
            node.value = ast.Constant(0)
    return ast.dump(tree)


def meter_loosened(base, head, git):
    """New ways around the meter, even when no changed line looks like spending."""
    try:
        before = survey(base, git)[0]
    except (ValueError, SyntaxError, RecursionError):
        return []  # No meter to leave yet. The line rules still apply.
    try:
        after = survey(head, git)[0]
    except (ValueError, SyntaxError, RecursionError):
        return ["src: the spending meter cannot be verified"]
    found = [
        f"{name.replace('.', '/')}.py: paid calls outside the spending meter"
        for name in sorted(after - before)
    ]
    if _seam(git("show", f"{base}:{SEAM_PATH}")) != _seam(
        git("show", f"{head}:{SEAM_PATH}")
    ):
        found.append(f"{SEAM_PATH}: how requests reach the spending meter")
    return found


def provable(reasons, diff, base, head, files, git):
    """The flagged reasons that the caps already bound. One doubt returns none."""
    suffix = ": model use"
    paths = {reason.removesuffix(suffix) for reason in reasons}
    if not reasons or any(not reason.endswith(suffix) for reason in reasons):
        return []  # Cost controls, paid keys, runners and schedules are the owner's.
    touched = {}
    for path, _, text in changes(diff):
        touched.setdefault(path, []).append(text)
    if any(path in files for path in touched):
        return []
    try:
        surveys = [survey(ref, git) for ref in (base, head)]
        for path in paths:
            if not (path.startswith("src/") and path.endswith(".py")):
                return []
            if any(_module(path) in exposed for _, exposed in surveys):
                return []
            if path != SEAM_PATH and any(
                UNPROVABLE.search(text) for text in touched[path]
            ):
                return []
    except (KeyError, ValueError, SyntaxError, RecursionError):
        return []
    return list(reasons)
