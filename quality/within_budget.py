"""Show that a flagged change cannot pass the spending caps. Never trust the PR's claims.

`src/model_budget.py` refuses any request that could pass the caps the owner
approved. So a change that only alters what is sent through that meter cannot
raise spending above them. This module proves "only through the meter" from
both Git trees. Anything it cannot prove stays with the owner.
"""

import ast
import builtins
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
# The only way in that meters whatever client it is given.
SEAM_ENTRY = "run_editorial_preparation"
# Ways to reach a module or a name without writing it down. The application uses
# none of them, and one that appears sends every flagged change to the owner.
RUNTIME_MODULES = {"importlib", "runpy", "pkgutil", "builtins", "inspect", "gc"}
RUNTIME_NAMES = {
    *("__import__", "exec", "eval", "vars", "globals", "locals"),
    *("__dict__", "__globals__", "__builtins__", "__getattribute__", "__getattr__"),
    *("modules", "attrgetter", "methodcaller", "setattr"),
}
# Never part of a paid run. Loading one from the application cannot be verified.
UNSURVEYED = ("tests/", "quality/")
# Application code started from a workflow or a shell script, out of sight here.
INLINE = re.compile(r"\b(?:from|import)\s+src\b")
SCRIPT = re.compile(r".*\.(?:ya?ml|sh)")
# Files whose changed lines can open, pay for or unmeter a call.
RUNS = re.compile(r".*\.(?:py|ya?ml|sh|toml|cfg|ini|txt)")
HOSTS = re.compile(r"api\.(?:openai|anthropic)\.com")
SDK = re.compile(r"openai|anthropic|litellm")
# The only application files that may open a client for the meter. Any other file
# that opens one, or reads a paid key, counts as unmetered whatever it does next.
# This file is a cost control, so only the owner can extend the list.
METERED_OPENERS = {"src.morning"}
PAID_KEY = re.compile(r"API_KEY")
# Plain web libraries. A `post` on anything else may be a vendor client's.
WEB = {"requests", "urllib"}
# Parts of a vendor client that send billed requests.
PAID_PARTS = {
    *("call_json", "chat", "completions", "responses", "messages", "embeddings"),
    *("images", "audio", "videos", "batches", "beta", "realtime", "fine_tuning"),
}
PAID_PATH = re.compile(r"/(?:completions|responses|messages|embeddings)\b")
# A line with any of these could unmeter a call that another file makes.
UNMETERS = re.compile(
    r"API_KEY|budget|clock|\bnow\b|max_retries|kv_client|KV_REST|__import__|importlib|runpy|"
    r"getattr|setattr|globals|\bexec\(|\beval\(|sys\.modules",
    re.IGNORECASE,
)
# In a flagged file, neither may a line open or pay for a call. Elsewhere the
# survey finds those by route, and a source may be named after a vendor. Sizes,
# prompt text, token ceilings and attempts are fine: the meter prices each request.
UNPROVABLE = re.compile(
    UNMETERS.pattern + r"|openai|anthropic|call_json|completions|confirm.paid|"
    r"\bsummarize_release\b|\brank_\w+\(|\bgpt-",
    re.IGNORECASE,
)


def _module(path):
    name = path.removesuffix(".py").replace("/", ".")
    return name.removesuffix(".__init__")


def _sources(ref, git):
    """All application code. Anything that hides a route makes the proof fail."""
    listed = git("ls-tree", "-r", "--name-only", ref).splitlines()
    code = [path for path in listed if path.endswith(".py")]
    sources = {
        _module(path): git("show", f"{ref}:{path}")
        for path in code
        if not path.startswith(UNSURVEYED)
    }
    for path in filter(SCRIPT.fullmatch, listed):
        if INLINE.search(git("show", f"{ref}:{path}")):
            raise ValueError(f"{path} runs application code inline")
    # Names that only an altered import path, or a test, would make loadable.
    tops = {name.split(".")[0] for name in sources}
    hidden = {part for path in code for part in _module(path).split("/")}
    hidden = {part for name in hidden for part in name.split(".")} - tops
    return sources, hidden


def _loads(tree, hidden, modules):
    """Refuse code whose imports and names cannot be read from its text."""
    known, direct = hidden | RUNTIME_MODULES, set()
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module] if not node.level else []
            project = node.level or node.module.split(".")[0] in modules
            if project and any(alias.name == "*" for alias in node.names):
                raise ValueError("A wildcard import hides what it brings in")
            if RUNTIME_NAMES & {alias.name for alias in node.names}:
                raise ValueError("A name is looked up while running")
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr":
            # Other libraries' modules and plain values may be read by any name.
            wanted, holder = node.args[1:2], node.args[:1]
            if not all(isinstance(name, ast.Constant) for name in wanted) and not (
                isinstance(holder[0], ast.Name) and holder[0].id == "logging"
            ):
                raise ValueError("A name is looked up while running")
            direct.add(id(node.func))
        elif isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name in RUNTIME_NAMES or (name == "getattr" and id(node) not in direct):
                raise ValueError(f"{name} hides what is used")
        for name in names:
            if name.split(".")[0] in known:
                raise ValueError(f"{name} cannot be followed")


def _only_enters(tree):
    """Whether a module uses the seam solely through its metered entry."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == SEAM for alias in node.names):
                return False
        elif isinstance(node, ast.Attribute):
            if node.attr == SEAM.split(".")[-1]:
                return False
        elif isinstance(node, ast.ImportFrom):
            names = {alias.name for alias in node.names}
            if (node.module or "").split(".")[-1] == SEAM.split(".")[-1]:
                if names - SEAM_SIZES - {SEAM_ENTRY}:
                    return False
            elif SEAM.split(".")[-1] in names:
                return False
    return True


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


def _attributes(tree):
    """Names read from something else, including through a literal `getattr`."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr":
            found.update(a.value for a in node.args[1:2] if isinstance(a, ast.Constant))
    return found


def _strings(tree):
    """Text as the program sees it, whatever its layout in the file."""
    nodes = (node for node in ast.walk(tree) if isinstance(node, ast.Constant))
    return [node.value for node in nodes if isinstance(node.value, str)]


def _pays(tree):
    """Whether a module could send a billed request, given a client."""
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.name for node in ast.walk(tree) if isinstance(node, ast.alias)}
    names &= {"call_json"}  # A plain variable may well be called `images`.
    if any(
        isinstance(node, ast.Attribute)
        and node.attr in ("post", "request")
        and ast.unparse(node.value) not in WEB
        for node in ast.walk(tree)
    ):
        return True
    return bool((_attributes(tree) | names) & PAID_PARTS) or any(
        HOSTS.search(text) or PAID_PATH.search(text) for text in _strings(tree)
    )


def _opens_client(tree):
    """Whether a module could create a paid client. A type annotation cannot."""
    if any(HOSTS.search(text) or PAID_KEY.search(text) for text in _strings(tree)):
        return True
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(SDK.search(a.name.split(".")[0]) for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and SDK.search(
            (node.module or "").split(".")[0]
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
    sources, hidden = _sources(ref, git)
    if METER not in sources or SEAM not in sources:
        raise ValueError("No spending meter")
    modules = set(sources)
    trees = {name: ast.parse(source) for name, source in sources.items()}
    for tree in trees.values():
        _loads(tree, hidden, {name.split(".")[0] for name in modules})
    packages = {
        name
        for name in modules
        if any(other.startswith(name + ".") for other in modules)
    }
    imports = {
        name: _imports(name, tree, name in packages, modules)
        for name, tree in trees.items()
    }
    # Import paths alone miss aliases such as `import src as app; app.module`. So
    # an attribute with a module's name counts as that module, whatever holds it.
    called = {}
    for name in modules - packages:
        if "." in name:
            called.setdefault(name.split(".")[-1], set()).add(name)
    for name, tree in trees.items():
        for word in _attributes(tree) & called.keys():
            imports[name] |= called[word] - {name}
    openers = {name for name in modules if _opens_client(trees[name])}
    # The seam's other names include a paid helper and the client class itself.
    for name, tree in trees.items():
        if name != SEAM and SEAM in imports[name] and not _only_enters(tree):
            imports[name] |= imports[SEAM]
            openers.add(name)
    callers = {name for name in modules if _pays(trees[name])} - {SENDER}
    meter = {METER, SEAM}
    # Even with a permitted client, whoever can reach both it and a paid call can join
    # them, wherever the client is made. The program that loads both always can.
    unmetered = openers - METERED_OPENERS - meter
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


PLAIN = re.compile(r"(?:str|int|float|bool)(?: \| None)?")


def _functions(sources):
    """Functions that a name can only mean one thing for, by module and name."""
    found = {}
    for name, source in sources.items():
        tree = ast.parse(source)
        stored = [
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
        ]
        defined = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        ]
        brought = [
            (alias.asname or alias.name)
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in node.names
        ]
        bound = stored + defined + brought
        for node in ast.walk(tree):
            if isinstance(node, ast.arg):
                bound.append(node.arg)
            elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
                bound.append(node.name)
            elif isinstance(node, ast.MatchMapping):
                bound.append(node.rest)
        for node in tree.body:
            if isinstance(node, ast.Import) and "subprocess" not in sources:
                # The real library, under a name that nothing here can replace.
                if [(a.name, a.asname) for a in node.names] == [("subprocess", None)]:
                    if bound.count("subprocess") == 1:
                        found[name, "subprocess"] = "library"
            if isinstance(node, ast.FunctionDef) and not node.decorator_list:
                if bound.count(node.name) == 1:
                    found[name, node.name] = node
            elif isinstance(node, ast.ImportFrom) and not node.level:
                for alias in node.names:
                    if not alias.asname and bound.count(alias.name) == 1:
                        found[name, alias.name] = (node.module, alias.name)
    return found


def _is_text(node, module, functions, seen=()):
    """Whether an expression can only be a plain value, never a client."""
    if isinstance(node, ast.Constant | ast.JoinedStr):
        return True
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Attribute):
        # Only a value read from a finished command, `run(...).stdout.strip()`.
        run = node.func.value
        return (
            node.func.attr == "strip"
            and isinstance(run, ast.Attribute)
            and run.attr == "stdout"
            and isinstance(run.value, ast.Call)
            and ast.unparse(run.value.func) == "subprocess.run"
            and functions.get((module, "subprocess")) == "library"
        )
    if not isinstance(node.func, ast.Name):
        return False
    target = (module, node.func.id)
    while isinstance(functions.get(target), tuple):
        if target in seen:
            return False
        seen = (*seen, target)
        target = functions[target]
    function = functions.get(target)
    if not isinstance(function, ast.FunctionDef) or target in seen:
        return False
    parts = list(ast.walk(function))
    if any(
        isinstance(p, ast.Yield | ast.YieldFrom | ast.Lambda | ast.FunctionDef)
        and p is not function
        for p in parts
    ):
        return False
    return all(
        p.value is None or _is_text(p.value, target[0], functions, (*seen, target))
        for p in parts
        if isinstance(p, ast.Return)
    )


def _plain_options(options, sources):
    """Whether every caller of the seam gives these options a plain value."""
    functions = _functions(sources)
    # A function that something else replaces is not the one that was read.
    replaced = set()
    for source in sources.values():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
                replaced.add(node.attr)
    functions = {key: f for key, f in functions.items() if key[1] not in replaced}
    if replaced & {"run", "stdout", "strip"}:
        functions = {key: f for key, f in functions.items() if f != "library"}
    for name, source in sources.items():
        tree, direct = ast.parse(source), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and SEAM_ENTRY == getattr(
                node.func, "id", None
            ):
                direct.add(id(node.func))
                for word in node.keywords:
                    if word.arg is None or (
                        word.arg in options
                        and not _is_text(word.value, name, functions)
                    ):
                        return False
        for node in ast.walk(tree):
            # Under another name, or as a value, its calls cannot be followed.
            if isinstance(node, ast.alias) and node.name == SEAM_ENTRY:
                if node.asname:
                    return False
            elif isinstance(node, ast.Name | ast.Attribute):
                word = node.id if isinstance(node, ast.Name) else node.attr
                if word == SEAM_ENTRY and id(node) not in direct:
                    return False
    return True


# Ways to use the database that leave every record they did not name alone. A
# module that names the spending record is flagged by its own changed line.
STORE = "src.kv_client"
REACHES_STORE = re.compile(
    r"KV_|REDIS|UPSTASH|\bsrc[./]|(?<![\w-])python[\d.]*(?![\w-])", re.IGNORECASE
)
STORE_SAFE = {
    *("kv_configured", "kv_get", "kv_get_raw", "kv_set_if_absent"),
    *("kv_compare_and_set", "kv_compare_and_set_keep_ttl"),
    "kv_compare_and_set_persistent",
}


def keeps_record(started, ref, git):
    """Whether these programs, and all they load, cannot erase the spending record."""
    sources, hidden = _sources(ref, git)
    trees = {name: ast.parse(source) for name, source in sources.items()}
    modules = set(trees)
    if not set(started) <= modules or STORE not in modules:
        return False
    imports = {
        name: _imports(
            name, tree, any(m.startswith(name + ".") for m in modules), modules
        )
        for name, tree in trees.items()
    }
    loaded = _reach(started, imports)
    if METER in loaded:
        return False
    for name in loaded - {STORE}:
        tree = trees[name]
        _loads(tree, hidden, {module.split(".")[0] for module in modules})
        # Prose may name a program. Other text could address or start one.
        prose = {
            id(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        }
        named = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and id(node) not in prose:
                if isinstance(node.value, str) and REACHES_STORE.search(node.value):
                    return False
            # A setting may be read by its name only, not searched for or passed on.
            elif isinstance(node, ast.Call) and ast.unparse(node.func) in (
                "os.getenv",
                "os.environ.get",
            ):
                if not (node.args and isinstance(node.args[0], ast.Constant)):
                    return False
                named.update(id(child) for child in ast.walk(node.func))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name | ast.Attribute) and id(node) not in named:
                word = node.id if isinstance(node, ast.Name) else node.attr
                if word in ("environ", "environb", "getenv", "executable"):
                    return False
            elif isinstance(node, ast.alias) and node.name in (
                "environ",
                "environb",
                "getenv",
                "executable",
            ):
                return False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == STORE for alias in node.names):
                    return False
            elif isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                if "kv_client" in names:
                    return False
                if (node.module or "").split(".")[-1] == "kv_client":
                    if not names <= STORE_SAFE:
                        return False
            elif isinstance(node, ast.Attribute) and node.attr == "kv_client":
                return False
    return True


def _downstream(tree):
    """The seam without details that cannot decide which client a call uses.

    Those are docstrings, fixed options given to the application functions that
    it calls, and optional parameters of plain types that it only hands to them.
    """
    tree = ast.parse(ast.unparse(tree))
    helpers, taken = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom | ast.Import):
            names = {alias.asname or alias.name for alias in node.names}
            taken |= names
            module = getattr(node, "module", None) or ""
            if module.startswith("src.") and module != METER:
                helpers |= names
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            taken.add(node.name)
            if ast.get_docstring(node, clean=False) is not None:
                node.body = node.body[1:] or [ast.Pass()]
    taken |= set(dir(builtins))
    options = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = node.func
            if ast.unparse(target) == "partial" and node.args:
                target = node.args[0]
            if isinstance(target, ast.Name) and target.id in helpers:
                options.append(node)
    for call in options:
        call.keywords = [
            k for k in call.keywords if not isinstance(k.value, ast.Constant)
        ]
    handed = [
        k for call in options for k in call.keywords if isinstance(k.value, ast.Name)
    ]
    only = {id(k.value) for k in handed}
    used = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and id(node) not in only
    }
    dropped = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == SEAM_ENTRY:
            kept = []
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                kind = ast.unparse(arg.annotation) if arg.annotation else ""
                if (
                    PLAIN.fullmatch(kind)
                    and isinstance(default, ast.Constant)
                    and arg.arg not in used | taken
                ):
                    dropped.add(arg.arg)
                else:
                    kept.append((arg, default))
            node.args.kwonlyargs = [arg for arg, _ in kept]
            node.args.kw_defaults = [default for _, default in kept]
            inside = {id(child) for child in ast.walk(node)}
            for call in options:
                if id(call) in inside:
                    call.keywords = [
                        k
                        for k in call.keywords
                        if not (isinstance(k.value, ast.Name) and k.value.id in dropped)
                    ]
    return ast.dump(tree), dropped


def _seam_kept(base, head, git):
    """Whether requests still reach the meter as they did before."""
    before, after = (_seam(git("show", f"{ref}:{SEAM_PATH}")) for ref in (base, head))
    if ast.dump(before) == ast.dump(after):
        return True
    (old, _), (new, options) = _downstream(before), _downstream(after)
    if old != new:
        return False
    # A caller could hand its own client to an option.
    return not options or _plain_options(options, _sources(head, git)[0])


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
    return tree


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
    if not _seam_kept(base, head, git):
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
        # An unflagged file could still unmeter the calls that a flagged one enlarges.
        for path, lines in touched.items():
            if path == SEAM_PATH or path.startswith("tests/"):
                continue
            rule = UNPROVABLE if path in paths else UNMETERS
            if RUNS.fullmatch(path) and any(map(rule.search, lines)):
                return []
    except (KeyError, ValueError, SyntaxError, RecursionError):
        return []
    return list(reasons)
