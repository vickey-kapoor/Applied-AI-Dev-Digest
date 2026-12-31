"""Work beside the meter or beside a paid job costs nothing and needs no owner."""

import subprocess
import sys

import pytest
import yaml
from routine import spending
from test_within_budget import FLOW, MODEL, MORNING, SEAM, TREE, trees  # noqa: F401

DELIVER = (
    "  deliver:\n    runs-on: ubuntu-latest\n    steps:\n"
    "      - run: python -m src.deliver\n"
)
STORE = "        env:\n          KV_REST_API_URL: ${{ secrets.KV_REST_API_URL }}\n"
CHECK = "      - run: timeout 60 python3 -m src.check || echo 'Stays on main'\n" + STORE
READER = "from src.kv_client import kv_get_raw\n\nkv_get_raw('brief')\n"
PAID = TREE[FLOW].replace("jobs:", "permissions:\n  contents: read\njobs:")
WITH_DELIVER = {
    FLOW: PAID + DELIVER,
    "src/deliver.py": READER,
    "src/check.py": READER,
}


def deliver(steps, header="", before=DELIVER):
    """The deliver job with more in it, beside the unchanged paid job."""
    job = before.replace("    steps:\n", f"{header}    steps:\n")
    return {FLOW: PAID + job + steps}


def interpreter_with_yaml():
    for path in (sys.executable, "/usr/bin/python3"):
        probe = subprocess.run([path, "-I", "-c", "import yaml"], capture_output=True)
        if probe.returncode == 0:
            return path
    pytest.fail("This check needs an isolated interpreter with PyYAML")


def edited(path, *edits, source=None):
    source = source or TREE[path]
    for old, new in edits:
        assert old in source, old
        source = source.replace(old, new)
    return {path: source}


def split(path, old, new):
    assert old in TREE[path]
    return TREE[path].replace(old, new)


# One argument a line, as in the real files, so an added one is its own line.
LINES = {
    SEAM: split(
        SEAM,
        "(client: OpenAI, pool, *, require_budget=False):",
        "(\n    client: OpenAI,\n    pool,\n    *,\n    require_budget=False,\n):",
    ),
    MORNING: split(
        MORNING,
        "(OpenAI(), pool[:MAX_ITEMS], require_budget=True)",
        "(\n        OpenAI(),\n        pool[:MAX_ITEMS],\n        require_budget=True,\n    )",
    ),
}


def option(name="commit", use=True, default="None", kind=": str | None"):
    """The seam with one more optional parameter, handed to a function it calls."""
    edits = [
        (
            "    require_budget=False,\n",
            f"    require_budget=False,\n    {name}{kind}={default},\n",
        )
    ]
    if use:
        edits.append(
            ("assess(assessor, item)", f"assess(assessor, item, {name}={name})")
        )
    return edited(SEAM, *edits, source=LINES[SEAM])


def caller(value, name="commit", first=""):
    return edited(
        MORNING,
        ("require_budget=True,\n", f"require_budget=True,\n        {name}={value},\n"),
        ("    return run_", f"{first}    return run_"),
        source=LINES[MORNING],
    )


def seam(*edits):
    return edited(SEAM, *edits, source=LINES[SEAM])


@pytest.mark.parametrize(
    "after",
    [
        # The case that asked for no reason: another job reads the database.
        {FLOW: WITH_DELIVER[FLOW] + STORE},
        {FLOW: WITH_DELIVER[FLOW].replace("src.deliver", "src.deliver --limit 5")},
        {FLOW: WITH_DELIVER[FLOW] + DELIVER.replace("deliver:", "archive:") + STORE},
        deliver(CHECK, "    timeout-minutes: 9\n"),
        deliver(
            "      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0\n"
            "        with:\n          python-version: '3.11'\n" + CHECK
        ),
        {FLOW: PAID},
    ],
)
def test_a_job_that_cannot_reach_the_paid_key_is_free(trees, after):  # noqa: F811
    assert spending(*trees(after, WITH_DELIVER)) == []


@pytest.mark.parametrize(
    "old, new",
    [
        # The paid job itself, its triggers and the settings that it shares.
        ("secrets.KV_REST_API_URL", "secrets.OTHER_URL"),
        (
            "on: workflow_dispatch",
            "on: workflow_dispatch\nenv:\n  KV_REST_API_URL: other",
        ),
        ("on: workflow_dispatch", "on:\n  schedule:\n    - cron: '0 * * * *'"),
        # A paid key or a paid machine for the other job.
        (
            "run: python -m src.deliver\n",
            "run: x\n        env:\n          K: ${{ secrets.OPENAI_API_KEY }}\n",
        ),
        (
            "deliver:\n    runs-on: ubuntu-latest",
            "deliver:\n    runs-on: ubuntu-latest-16-cores",
        ),
        # The other job empties the spending record.
        ("src.deliver", "src.deliver; curl $KV/flushdb"),
        ("src.deliver", "src.deliver; curl $KV/del/model-budget:2027-01"),
    ],
)
def test_a_paid_job_and_what_it_shares_still_need_the_owner(trees, old, new):  # noqa: F811
    after = edited(FLOW, (old, new), source=WITH_DELIVER[FLOW])
    assert spending(*trees(after, WITH_DELIVER))


@pytest.mark.parametrize(
    "old, new",
    [
        ("  prepare:\n", "  prepare:\n    needs: deliver\n"),
        ("  prepare:\n", "  prepare:\n    needs: [other, deliver]\n"),
        # Files can travel between jobs without a declared dependency.
        (
            "      - run: python -m src.morning\n",
            "      - uses: actions/download-artifact@v4\n      - run: python -m src.morning\n",
        ),
        # Both jobs may then hold the key.
        ("  deliver:\n", "  deliver:\n    secrets: inherit\n"),
        ("src.deliver", "src.deliver ${{ toJSON(secrets) }}"),
        (
            "on: workflow_dispatch\n",
            "on: workflow_dispatch\nenv:\n  K: ${{ secrets.OPENAI_API_KEY }}\n",
        ),
        # Text that a reader and GitHub may take differently.
        ("  deliver:\n", "  deliver: &same\n"),
    ],
)
def test_a_job_that_can_affect_the_paid_one_counts_as_paid(trees, old, new):  # noqa: F811
    extra = DELIVER.replace("deliver:", "other:")
    before = edited(FLOW, (old, new), source=WITH_DELIVER[FLOW] + extra)
    yaml.safe_load(before[FLOW])
    after = edited(
        FLOW, ("src.deliver", "src.deliver --MAX_ITEMS=9"), source=before[FLOW]
    )
    assert spending(*trees(after, before))


@pytest.mark.parametrize(
    "after",
    [
        seam(
            (
                "\n):\n",
                '\n):\n    """Meter every request."""\n',
            ),
        ),
        seam(("assess(assessor, item)", "assess(assessor, item, strict=True)")),
        option(),
        {**option(), **caller("None")},
        {
            **option(),
            **caller("'abc'"),
            MODEL: TREE[MODEL].replace("client, text)", "client, text, commit=None)"),
        },
    ],
)
def test_work_on_the_seam_that_leaves_the_meter_alone_is_free(trees, after):  # noqa: F811
    assert spending(*trees(after, LINES)) == []


@pytest.mark.parametrize(
    "after",
    [
        seam(("isinstance(client, OpenAI)", "False")),
        seam(
            ("ModelBudget().client(client)", "ModelBudget().client(client, free=True)"),
        ),
        seam(("assess(assessor, item)", "assess(client, item, strict=True)")),
        # An option that decides, replaces or hides something.
        seam(
            (
                "    require_budget=False,\n",
                "    require_budget=False,\n    free: bool = False,\n",
            ),
            ("if metered", "if metered and not free"),
        ),
        option(kind=""),
        option(kind=": OpenAI | None"),
        option("ModelBudget"),
        option("isinstance"),
        option("OpenAI"),
        option(use=False, default="make()"),
        seam(
            (
                "    require_budget=False,\n",
                "    require_budget=False,\n    spare: str | None = None,\n",
            ),
            ("assess(assessor,", "assess(spare or assessor,"),
        ),
        # A caller hands its own client to the option.
        {**option("spare"), **caller("OpenAI()", "spare")},
        {**option("spare"), **caller("make_client()", "spare")},
        {**option("spare"), **caller("made", "spare", "    made = make_client()\n")},
        {**option("spare"), **caller("getattr(pool, 'client')", "spare")},
        {**option("spare"), **caller("x", "spare", "    x = pool.model_client\n")},
        {**option("spare"), **caller("astuple(pool)[0]", "spare")},
    ],
)
def test_a_seam_change_that_could_bypass_the_meter_needs_the_owner(trees, after):  # noqa: F811
    assert spending(*trees(after, LINES))


RUN = "      - run: "


@pytest.mark.parametrize(
    "after",
    [
        # Anything but a known command could erase the spending record.
        deliver(RUN + 'redis-cli -u "$U" --scan | xargs redis-cli del\n' + STORE),
        deliver(RUN + "python3 -m src.check; ./clean.sh\n" + STORE),
        deliver(RUN + "python3 -m src.check $(./clean.sh)\n" + STORE),
        deliver(
            RUN + "|\n          python3 -m src.check\n          ./clean.sh\n" + STORE
        ),
        deliver(RUN + "python3 clean.py\n" + STORE),
        deliver(RUN + "python3 -m src.missing\n" + STORE),
        # The paid path itself, started again with the record in reach.
        deliver(RUN + "python3 -m src.morning\n" + STORE),
        # Other code, or the same command made to do something else.
        deliver(RUN + "./clean.sh\n" + CHECK),
        deliver("      - uses: someone/clean@v1\n" + CHECK),
        deliver(
            "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
            "        with:\n          ref: other\n" + CHECK
        ),
        deliver(CHECK + "          PYTHONPATH: other\n"),
        deliver(CHECK + "        shell: ./clean.sh {0}\n"),
        deliver(CHECK + "        working-directory: other\n"),
        deliver(CHECK, "    container: someone/image\n"),
        deliver(CHECK, "    env:\n      BASH_ENV: clean.sh\n"),
        deliver(CHECK.replace("secrets.KV_REST_API_URL", "secrets.OTHER_URL")),
        # A job that can start a paid workflow, with or without the database.
        deliver(RUN + "gh workflow run daily-news.yml\n"),
        deliver(
            RUN + "python3 -m src.check\n", "    permissions:\n      actions: write\n"
        ),
        deliver(CHECK, "    permissions: write-all\n"),
        deliver(CHECK + "          GH_TOKEN: ${{ github.token }}\n"),
        deliver(CHECK + "          DIGEST_X: ${{ github.token }}\n"),
        deliver(CHECK + "          DIGEST_X: ${{ secrets.OTHER }}\n"),
        deliver(CHECK, "    concurrency: morning\n"),
        # The started program, or one that it loads, can erase records.
        *(
            {**deliver(CHECK), "src/check.py": source}
            for source in (
                "from src.kv_client import kv_eval\n\nkv_eval('x', [], [])\n",
                "from src.kv_client import kv_delete as drop\n\ndrop('x')\n",
                "import src.kv_client as kv\n\nkv.kv_delete('x')\n",
                "from src import kv_client\n\nkv_client.kv_delete('x')\n",
                "import src\n\nsrc.kv_client.kv_delete('x')\n",
                "import subprocess\n\nsubprocess.run('clean $KV_REST_API_URL', shell=True)\n",
                "import os\n\nURL = [v for v in os.environ.values() if 'http' in v]\n",
                "from os import environ\n\nURL = environ['X']\n",
                "import os\n\nURL = os.getenv('K' + 'V')\n",
                "import subprocess, sys\n\nsubprocess.run([sys.executable, '-m', 'x'])\n",
                "import subprocess\n\nsubprocess.run(['python3', 'clean.py'])\n",
                "import subprocess\n\nsubprocess.run(['./run', 'src.cleaner'])\n",
                "import importlib\n\nimportlib.import_module('src.' + 'x')\n",
                "from src.model_budget import ModelBudget\n",
                "def broken(\n",
            )
        ),
        {
            **deliver(CHECK),
            "src/check.py": "from src.helper import clean\n\nclean()\n",
            "src/helper.py": "from src.kv_client import kv_eval as clean\n",
        },
    ],
)
def test_a_job_that_could_erase_the_spending_record_needs_the_owner(trees, after):  # noqa: F811
    assert spending(*trees(after, WITH_DELIVER))


def test_a_job_with_unstated_or_dispatch_rights_needs_the_owner(trees):  # noqa: F811
    for rights in ("", "permissions:\n  actions: write\n", "permissions: write-all\n"):
        flow = PAID.replace("permissions:\n  contents: read\n", rights) + DELIVER
        before = {**WITH_DELIVER, FLOW: flow}
        assert spending(*trees({FLOW: flow + CHECK}, before))


def test_a_database_job_is_checked_without_local_yaml(trees, monkeypatch):  # noqa: F811
    monkeypatch.setattr("cost_equivalence._SYSTEM_PYTHON", interpreter_with_yaml())
    monkeypatch.setitem(sys.modules, "yaml", None)
    assert spending(*trees(deliver(CHECK), WITH_DELIVER)) == []
    assert spending(*trees(deliver(RUN + "./clean.sh\n" + CHECK), WITH_DELIVER))


COMMIT = """import subprocess


def _git(*args):
    return subprocess.run(["git", *args], capture_output=True).stdout.strip()


def current_commit():
    try:
        return _git("rev-parse", "HEAD")
    except OSError:
        return None
"""


def passes(value, first="", top="", commit=COMMIT):
    """The morning job hands the seam's new option this value."""
    after = caller(value, "spare", first)
    after[MORNING] = top + after[MORNING]
    return {**option("spare"), **after, "src/commit.py": commit}


def test_an_option_filled_by_a_function_that_returns_text_is_free(trees):  # noqa: F811
    after = passes("current_commit()", top="from src.commit import current_commit\n")
    assert spending(*trees(after, LINES)) == []


@pytest.mark.parametrize(
    "after",
    [
        # The client is already there under a name that says nothing.
        passes("sdk"),
        passes("SDK"),
        passes("pool.sdk"),
        passes("pool[0]"),
        passes("sdk or None"),
        passes("(lambda: sdk)()"),
        passes("make()"),
        passes("make().strip()"),
        passes("subprocess.run([]).stdout.strip()", first="    subprocess = pool\n"),
        {
            **passes("current_commit()", top="from src.commit import current_commit\n"),
            "subprocess.py": "run = None\n",
        },
        *(
            passes(
                "current_commit()",
                top="from src.commit import current_commit\n",
                commit=commit,
            )
            for commit in (
                COMMIT.replace("return None", "return SDK"),
                COMMIT.replace("def current_commit", "@swap\ndef current_commit"),
                COMMIT + "\n\ncurrent_commit = other\n",
                COMMIT + "\n\ndef current_commit():\n    return SDK\n",
                "def current_commit():\n    yield SDK\n",
                "def current_commit():\n    return current_commit()\n",
                COMMIT.replace("def _git(", "def _git(subprocess, "),
                COMMIT.replace("import subprocess", "from src.other import subprocess"),
                COMMIT.replace("import subprocess", "import src.other as subprocess"),
                COMMIT.replace("    try:", "    subprocess = SDK\n    try:"),
                COMMIT + "\n\nsubprocess.run = SDK\n",
                "from src.commit import current_commit\n",
                "from src.other import current_commit\n",
            )
        ),
        passes(
            "current_commit()",
            top="import src.commit\nfrom src.commit import current_commit\n"
            "src.commit.current_commit = SDK\n",
        ),
        passes(
            "current_commit()",
            first="    current_commit = pool.sdk\n",
            top="from src.commit import current_commit\n",
        ),
        # The seam's entry is reached in a way that hides what it is given.
        {
            **option("spare"),
            **edited(
                MORNING,
                (
                    "require_budget=True,\n",
                    "require_budget=True,\n        **pool.more,\n",
                ),
                source=LINES[MORNING],
            ),
        },
        {
            **option("spare"),
            "src/other.py": "from src.editorial_v2 import run_editorial_preparation as go\n\ngo(1, 2, spare=SDK)\n",
        },
        {
            **option("spare"),
            "src/other.py": "from src.editorial_v2 import run_editorial_preparation\n\n"
            "go = run_editorial_preparation\ngo(1, 2, spare=SDK)\n",
        },
    ],
)
def test_an_option_that_could_carry_a_client_needs_the_owner(trees, after):  # noqa: F811
    before = {**LINES, MORNING: LINES[MORNING].replace("(pool):", "(pool, sdk=None):")}
    after = {
        path: source.replace("(pool):", "(pool, sdk=None):")
        if path == MORNING
        else source
        for path, source in after.items()
    }
    assert spending(*trees(after, before))
