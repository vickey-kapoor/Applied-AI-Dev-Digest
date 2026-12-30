"""Changes the spending caps already bound pass. Every doubt goes to the owner."""

import json
import subprocess
from pathlib import Path

import pytest

from measure import git
from plan import POLICY
from routine import flagged, spending
from within_budget import survey

ROOT = Path(__file__).resolve().parents[1]
SEAM = "src/editorial_v2.py"
ADAPTER = "src/fetchers/feed_adapter.py"
MODEL = "src/editorial_model.py"
NOON = "src/news_ranker.py"
MORNING = "src/morning.py"
FLOW = ".github/workflows/morning.yml"
TREE = {
    "src/__init__.py": "",
    "src/fetchers/__init__.py": "",
    "src/kv_client.py": "def kv_get_raw(key):\n    return None\n",
    "src/openai_call.py": "def call_json(client, **sent):\n    return client.chat.completions.create(**sent)\n",
    "src/model_budget.py": "from src.kv_client import kv_get_raw\n\n\nclass ModelBudget:\n    pass\n",
    MODEL: (
        "from src.openai_call import call_json\n\nEXCERPT = 1800\n\n\n"
        "def assess(client, text):\n    return call_json(\n        client,\n        prompt=text[:EXCERPT],\n"
        "        max_output_tokens=16000,\n    )\n"
    ),
    SEAM: (
        "from openai import OpenAI\n"
        "from src.editorial_model import assess\n"
        "from src.model_budget import ModelBudget\n\n"
        "ASSESSMENT_LIMIT = 25\nASSESSMENT_BATCH_SIZE = 15\n\n\n"
        "def run_editorial_preparation(client: OpenAI, pool, *, require_budget=False):\n"
        "    metered = require_budget or isinstance(client, OpenAI)\n"
        "    assessor = ModelBudget().client(client) if metered else client\n"
        "    return [assess(assessor, item) for item in pool[:ASSESSMENT_LIMIT]]\n"
    ),
    ADAPTER: "MAX_ITEMS = 20\n",
    MORNING: (
        "from openai import OpenAI\n"
        "from src.editorial_v2 import run_editorial_preparation\n"
        "from src.fetchers.feed_adapter import MAX_ITEMS\n\n\n"
        "def prepare(pool):\n    return run_editorial_preparation(OpenAI(), pool[:MAX_ITEMS], require_budget=True)\n"
    ),
    # The noon digest pays without the meter.
    "src/constants.py": "MAX_ITEMS_PER_SOURCE = 2\n",
    NOON: (
        "from openai import OpenAI\nfrom src.openai_call import call_json\n\n\n"
        "def rank(items):\n    return call_json(OpenAI(), prompt=str(items), max_output_tokens=16000)\n"
    ),
    "main.py": (
        "from src.constants import MAX_ITEMS_PER_SOURCE\nfrom src.news_ranker import rank\n\n"
        "rank(list(range(MAX_ITEMS_PER_SOURCE)))\n"
    ),
    FLOW: (
        "on: workflow_dispatch\njobs:\n  prepare:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: python -m src.morning\n        env:\n"
        "          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}\n"
        "          DIGEST_DAILY_MODEL_BUDGET_USD: ${{ vars.CAP }}\n"
        "          KV_REST_API_URL: ${{ secrets.KV_REST_API_URL }}\n"
    ),
}


@pytest.fixture
def trees(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    git("init", "-q")

    blobs = {}

    def blob(source):
        if source not in blobs:
            blobs[source] = subprocess.check_output(
                ["git", "hash-object", "-w", "--stdin"], input=source, text=True
            ).strip()
        return blobs[source]

    def tree(files):
        git("read-tree", "--empty")
        rows = [
            f"100644 {blob(source)}\t{path}\n"
            for path, source in files.items()
            if source is not None
        ]
        subprocess.run(
            ["git", "update-index", "--index-info"],
            input="".join(rows),
            text=True,
            check=True,
        )
        return git("write-tree")

    def build(after, before=()):
        old = {**TREE, **dict(before)}
        new = dict(old)
        for path, edit in after.items():
            if isinstance(edit, tuple):
                assert edit[0] in old[path]
                new[path] = old[path].replace(*edit)
            else:
                new[path] = edit
        return tree(old), tree(new), POLICY["cost"], git

    return build


@pytest.mark.parametrize(
    "after",
    [
        {ADAPTER: ("20", "60")},
        {MODEL: ("1800", "3600")},
        {MODEL: ("16000", "24000")},
        {SEAM: ("ASSESSMENT_LIMIT = 25", "ASSESSMENT_LIMIT = 40")},
        {ADAPTER: ("20", "60"), "docs/NOTES.md": "More candidates.\n"},
        # Another source file that only names a vendor.
        {ADAPTER: ("20", "60"), "src/fetchers/posts.py": "NAME = 'Anthropic'\n"},
    ],
)
def test_changes_bounded_by_the_caps_need_no_owner(trees, after):
    change = trees(after)
    assert flagged(*change), "the control must still notice the change"
    assert spending(*change) == []


@pytest.mark.parametrize(
    "after",
    [
        # The limits, the check and who can approve.
        {"src/model_budget.py": TREE["src/model_budget.py"] + "APPROVED_DAILY = 7\n"},
        {"src/kv_client.py": ("None", "'{}'")},
        {"src/openai_call.py": ("**sent)", "n=5, **sent)")},
        {"quality/owner_files.json": "[]\n"},
        {"quality/within_budget.py": "x = 1\n"},
        {"quality/routine.py": "x = 1\n"},
        {"quality/enforce.py": "x = 1\n"},
        {"quality/trusted.py": "x = 1\n"},
        {".github/workflows/approve-cost.yml": "on: push\n"},
        # A bounded change cannot carry one of those along.
        {ADAPTER: ("20", "60"), "quality/trusted.py": "x = 1\n"},
        {ADAPTER: ("20", "60"), "src/kv_client.py": ("None", "'{}'")},
        {ADAPTER: ("20", "60"), NOON: ("16000", "32000")},
        # The noon digest is not metered, and neither is what feeds it.
        {NOON: ("16000", "32000")},
        {"src/constants.py": ("2", "9")},
        {"main.py": "MAX_CANDIDATES = 90\n" + TREE["main.py"]},
        {
            "main.py": "from src.fetchers import feed_adapter\n" + TREE["main.py"],
            ADAPTER: ("20", "60"),
        },
        # Paid keys, clients, schedules and settings.
        {FLOW: ("${{ vars.CAP }}", "'70'")},
        {FLOW: ("on: workflow_dispatch", "on:\n  schedule:\n    - cron: '0 * * * *'")},
        {".github/workflows/new.yml": TREE[FLOW]},
        {MODEL: ("EXCERPT = 1800", "EXCERPT = 1800\nMODEL = 'gpt-9'")},
        {ADAPTER: "import openai\nMAX_ITEMS = 60\nopenai.OpenAI()\n"},
        {ADAPTER: "from src.openai_call import call_json\nMAX_ITEMS = 60\n"},
        {
            ADAPTER: "import os\nMAX_ITEMS = 60\nos.environ['DIGEST_DAILY_MODEL_BUDGET_USD'] = '70'\n"
        },
        {ADAPTER: "import src.model_budget as m\nMAX_ITEMS = 60\nm.PRICES = {}\n"},
        # A second database starts a second allowance.
        {FLOW: ("secrets.KV_REST_API_URL", "secrets.OTHER_URL")},
        {
            MORNING: "import os\nos.environ['KV_REST_API_URL'] = 'https://other'\n"
            + TREE[MORNING]
        },
        {
            MORNING: "import os\nos.environ.update(\n    {\n"
            "        'KV_REST_API_URL': 'https://other',\n    }\n)\n" + TREE[MORNING]
        },
        # Another file unmeters what the flagged one enlarges.
        {MODEL: ("1800", "3600"), MORNING: "setattr(x, 'y', 1)\n" + TREE[MORNING]},
        {MODEL: ("1800", "3600"), "setup.cfg": "[env]\nKV_REST_API_URL = other\n"},
        # The meter files spending under the date it is given.
        {
            MODEL: ("1800", "3600"),
            "src/when.py": "def today(cutoff):\n    return clock(cutoff)\n",
        },
        # Around the meter.
        {SEAM: ("if metered else client", "if False else client")},
        {SEAM: ("assess(assessor", "assess(client")},
        {SEAM: ("ASSESSMENT_LIMIT = 25", "ASSESSMENT_LIMIT = compute()")},
        {MORNING: ("require_budget=True", "require_budget=False")},
        # Unreadable, or no meter at all.
        {ADAPTER: "MAX_ITEMS = 60\ndef (\n"},
        {ADAPTER: ("20", "60"), "src/model_budget.py": None},
    ],
)
def test_everything_else_still_goes_to_the_owner(trees, after):
    assert spending(*trees(after))


def test_a_reroute_around_the_meter_is_noticed_without_a_spending_line(trees):
    after = {
        MORNING: TREE[MORNING]
        .replace(
            "editorial_v2 import run_editorial_preparation",
            "editorial_model import assess",
        )
        .replace(
            "run_editorial_preparation(OpenAI(), pool[:MAX_ITEMS], require_budget=True)",
            "assess(CLIENT, pool)",
        )
        .replace("\n\n\ndef", "\n\nMAKE = OpenAI\nCLIENT = MAKE()\n\n\ndef")
    }
    assert f"{MORNING}: paid calls outside the spending meter" in spending(
        *trees(after)
    )


@pytest.mark.parametrize(
    "opener",
    [
        "from openai import OpenAI as Client\nfrom src.editorial_model import assess\n\nassess(Client(), '')\n",
        "from openai import OpenAI\nfrom src.editorial_model import assess\n\nmake = OpenAI\nassess(make(), '')\n",
        "import openai\nfrom .editorial_model import assess\n\nassess(openai.OpenAI(), '')\n",
        "from openai import *\nfrom src import editorial_model\n\neditorial_model.assess(OpenAI(), '')\n",
    ],
)
def test_a_module_that_pays_directly_exposes_the_prompts_it_shares(trees, opener):
    """Once anything unmetered uses a prompt, its size is unbounded again."""
    before = {"src/side.py": opener}
    assert spending(*trees({MODEL: ("1800", "3600")}, before))
    assert spending(*trees({ADAPTER: ("20", "60")}, before)) == []


FACTORY = "from openai import OpenAI\n\n\ndef connect():\n    return OpenAI()\n"
JOIN = (
    "from src.factory import connect\nfrom src.editorial_model import assess\n\n"
    "assess(connect(), '')\n"
)


@pytest.mark.parametrize(
    "before",
    [
        {"src/side.py": JOIN},
        {"evals/side.py": JOIN},
        # Programs and packages outside src.
        {"jobs/side.py": JOIN},
        {
            "src/side.py": "from scripts.run_digest import run\n\nrun()\n",
            "scripts/run_digest.py": f"def run():\n    {JOIN!r}\n" + JOIN,
        },
        # The seam's other names take a client without metering it.
        {
            "src/side.py": (
                "from src.factory import connect\nfrom src.editorial_v2 import assess\n\n"
                "assess(connect(), '')\n"
            )
        },
        {
            "src/side.py": (
                "from src.factory import connect\nfrom src import editorial_v2\n\n"
                "editorial_v2.assess(connect(), '')\n"
            )
        },
        {
            "src/side.py": (
                "from src.editorial_v2 import OpenAI, assess\n\nassess(OpenAI(), '')\n"
            )
        },
        {
            "src/side.py": (
                "import src.constants\n\n"
                "src.editorial_v2.assess(src.editorial_v2.OpenAI(), '')\n"
            )
        },
        {
            "src/side.py": (
                "import src.constants\n\n"
                "src.editorial_model.assess(src.factory.connect(), '')\n"
            )
        },
        {
            "src/side.py": (
                "import src.constants\nimport src as app\n\n"
                "app.editorial_model.assess(app.editorial_v2.OpenAI(), '')\n"
            )
        },
        {
            "src/side.py": (
                "import src.constants\nimport src as app\n\n"
                "getattr(app, 'editorial_model').assess(\n"
                "    getattr(app, 'factory').connect(), ''\n)\n"
            )
        },
        # One more module between the program and each half.
        {
            "src/side.py": "from src import left, right\n\nright.go(left.connect())\n",
            "src/left.py": "from src.factory import connect\n",
            "src/right.py": (
                "from src.editorial_model import assess\n\n\n"
                "def go(client):\n    return assess(client, '')\n"
            ),
        },
    ],
)
def test_a_client_made_in_another_module_still_counts_as_unmetered(trees, before):
    """The factory never loads the paid helper, and its user never opens a client."""
    before = {"src/factory.py": FACTORY, **before}
    assert spending(*trees({MODEL: ("1800", "3600")}, before))
    assert spending(*trees({ADAPTER: ("20", "60")}, before)) == []


@pytest.mark.parametrize(
    "before",
    [
        {"src/side.py": "import importlib\n\nimportlib.import_module('src.x')\n"},
        {"src/side.py": "import runpy\n\nrunpy.run_module('src.x')\n"},
        {"src/side.py": "exec('import openai')\n"},
        {"src/side.py": "import src.constants\nfrom src import *\n"},
        {"src/side.py": "import src\n\nname = 'x'\ngetattr(src, name)\n"},
        {"src/side.py": "import src\n\nread = getattr\nread(src, 'x')\n"},
        {"src/side.py": "import src\n\nsrc.__dict__['x']\n"},
        {"src/side.py": "import sys\n\nsys.modules['src.x']\n"},
        {"src/side.py": "from operator import attrgetter\n"},
        {"src/side.py": "import tests.helper\n", "tests/helper.py": JOIN},
        {"src/side.py": "import run_digest\n", "scripts/run_digest.py": JOIN},
        {
            ".github/workflows/job.yml": "run: python -c 'from src.x import y'\n",
        },
    ],
)
def test_code_that_cannot_be_followed_leaves_everything_with_the_owner(trees, before):
    assert spending(*trees({ADAPTER: ("20", "60")}, before))


@pytest.mark.parametrize(
    "call",
    [
        "(\n    client.chat.completions\n    .create(max_tokens=16000)\n)",
        "(\n    client\n    .chat\n    .completions\n    .create(max_tokens=16000)\n)",
        "client.responses.create(max_output_tokens=16000)",
        "client.post('/chat' '/completions', body={'max_tokens': 16000})",
        "getattr(client, 'chat').completions.create(max_tokens=16000)",
    ],
)
def test_the_layout_of_a_paid_call_does_not_hide_it(trees, call):
    side = f"from openai import OpenAI\n\nclient = OpenAI()\n{call}\n"
    assert spending(*trees({"src/side.py": ("16000", "32000")}, {"src/side.py": side}))


@pytest.mark.parametrize(
    "side",
    [
        # Nothing in these files names the endpoint.
        "from openai import OpenAI\n\npath = '/chat/' + 'completions'\n"
        "OpenAI().post(path, body={'max_tokens': 16000})\n",
        "import os\nimport requests\n\nkey = os.environ['OPENAI_API_KEY']\n"
        "requests.post('https://api.op' + 'enai.com', json={'max_tokens': 16000})\n",
    ],
)
def test_a_paid_request_needs_no_familiar_name(trees, side):
    before = {"src/side.py": side}
    assert spending(*trees({"src/side.py": ("16000", "32000")}, before))


def test_a_listed_file_may_not_send_requests_itself(trees):
    """Nor may anything it loads."""
    raw = "def send(client, path):\n    return client.post(path)\n"
    after = {
        "src/raw.py": raw,
        MORNING: "from src.raw import send\n" + TREE[MORNING],
    }
    assert f"{MORNING}: paid calls outside the spending meter" in spending(
        *trees(after)
    )


def test_joining_a_factory_to_a_paid_call_is_noticed(trees):
    before = {"src/factory.py": FACTORY}
    after = {"src/side.py": JOIN}
    assert "src/side.py: paid calls outside the spending meter" in spending(
        *trees(after, before)
    )


def test_only_a_listed_file_may_open_a_client_for_the_meter(trees):
    """Even one that seems to feed the meter alone, until the owner lists it."""
    before = {
        "src/factory.py": FACTORY,
        MORNING: TREE[MORNING]
        .replace("from openai import OpenAI", "from src.factory import connect")
        .replace("OpenAI()", "connect()"),
    }
    assert spending(*trees({MODEL: ("1800", "3600")}, before))


def test_unrelated_work_is_still_not_flagged(trees):
    assert (
        flagged(
            *trees({MORNING: TREE[MORNING] + "\n\ndef status():\n    return 'held'\n"})
        )
        == []
    )


def test_the_real_noon_digest_is_unmetered_and_the_morning_path_is_metered():
    # The evidence run tests an exported tree, which is not a Git repository.
    files = [
        path.relative_to(ROOT).as_posix()
        for path in ROOT.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(ROOT).parts
    ]

    def tree(command, *args):
        if command == "ls-tree":
            return "\n".join(files)
        return (ROOT / args[0].partition(":")[2]).read_text(encoding="utf-8")

    unmetered, exposed = survey("HEAD", tree)
    assert {"src.news_ranker", "src.news_summarizer"} <= unmetered
    assert {"main", "src.constants", "src.fetcher"} <= exposed
    assert "src.editorial_v2" not in exposed


def test_everything_that_decides_an_approval_needs_the_owner():
    names = (
        "enforce",
        "recheck",
        "archive",
        "routine",
        "within_budget",
        "cost_equivalence",
        "pins",
        "plan",
        "trusted",
    )
    needed = {f"quality/{name}.py" for name in names} | {
        "src/model_budget.py",
        "src/kv_client.py",
        "src/openai_call.py",
        "evals/run_eval.py",
        "quality/owner_files.json",
        ".github/workflows/approve-cost.yml",
        ".github/workflows/archive-quality.yml",
        ".github/workflows/recheck-quality.yml",
    }
    assert needed <= set(json.loads((ROOT / "quality/owner_files.json").read_text()))
