"""Exercise the controller's spending decision on real, disposable Git trees."""

import subprocess
import sys
from pathlib import Path

import pytest

from measure import git
from plan import POLICY
from routine import spending

CALL = 'reply = call_json(client, model="gpt-6-luna", max_tokens=200)\n'
RANK = "src/news_ranker.py"
FLOW = ".github/workflows/ci.yml"
WORKFLOW = """name: CI
on: push
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - run: python -m pytest
"""


@pytest.fixture
def assess(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    git("init", "-q")

    def tree(files):
        git("read-tree", "--empty")
        for path, source in {"main.py": CALL, **files}.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source, encoding="utf-8")
            git("add", "--", path)
        return git("write-tree")

    def check(before, after):
        return spending(tree(before), tree(after), POLICY["cost"], git)

    return check


def test_equivalent_calls_and_limits_do_not_need_cost_approval(assess):
    before = {RANK: CALL, "src/constants.py": "MAX_ITEMS = 25\n"}
    after = {
        RANK: "reply = call_json(\n    client, model='gpt-6-luna', max_tokens=200,\n)\n",
        "src/constants.py": "MAX_ITEMS = 25  # per attempt\n",
    }
    assert assess(before, after) == []


def test_runner_annotation_is_not_a_runner_change(assess):
    note = WORKFLOW.replace("ubuntu-latest", "ubuntu-latest  # standard hosted image")
    assert assess({FLOW: WORKFLOW}, {FLOW: note}) == []


@pytest.mark.parametrize(
    "path, before, after",
    [
        (RANK, CALL, CALL.replace("200", "201")),
        (
            RANK,
            CALL.replace("client", "client, prompt='a b'"),
            CALL.replace("client", "client, prompt='a  b'"),
        ),
        (RANK, CALL, "# coding: latin-1\n" + CALL.rstrip() + "  # note\n"),
        (RANK, CALL, CALL.replace("luna", "sol")),
        (RANK, CALL, CALL + CALL),
        (RANK, CALL, CALL.replace("client", "client, require_budget=False")),
        (RANK, CALL, CALL.replace("client", "client, assessment_limit=50")),
        (RANK, CALL, CALL.replace("client", "client, prompt='a  b'")),
        (RANK, CALL, CALL.replace(")", "")),
        (RANK, CALL, "    " + CALL),
        (RANK, CALL, CALL.rstrip() + "  # layout\nextra = 1\n"),
        ("src/model_budget.py", "LIMIT = 25\n", "LIMIT=25\n"),
        ("src/openai_call.py", CALL, CALL.rstrip() + "  # note\n"),
        ("quality/routine.py", "x = 1\n", "x=1\n"),
        (FLOW, WORKFLOW, WORKFLOW.replace("ubuntu-latest", "ubuntu-latest-16-cores")),
        (FLOW, WORKFLOW, WORKFLOW.replace("ubuntu-latest", "ubuntu-latest#suffix")),
        (
            FLOW,
            WORKFLOW,
            WORKFLOW.replace("ubuntu-latest", "ubuntu-latest # note").replace(
                "push", "pull_request"
            ),
        ),
        pytest.param(
            ".github/workflows/recheck-quality.yml",
            WORKFLOW,
            WORKFLOW.replace("ubuntu-latest", "ubuntu-latest # note"),
            # The evidence compares cases by name, so this one keeps its first name.
            id=".github/workflows/quality.yml-before17-after17",
        ),
    ],
)
def test_changed_or_unverifiable_inputs_still_require_review(
    assess, path, before, after
):
    assert assess({path: before}, {path: after})


def test_mixed_changes_keep_the_actual_cost_reason(assess):
    before = {RANK: CALL, "src/constants.py": "MAX_ITEMS = 25\n"}
    after = {
        RANK: CALL.rstrip() + "  # unchanged\n",
        "src/constants.py": "MAX_ITEMS = 50\n",
    }
    assert assess(before, after) == ["src/constants.py: model use"]


def test_missing_blob_is_not_an_equivalence(assess):
    assert assess({}, {RANK: CALL})
    assert assess({RANK: CALL}, {})


@pytest.mark.parametrize(
    "workflow",
    [
        "run: |\n    runs-on: ubuntu-latest\n",
        "run: >\n    runs-on: ubuntu-latest\n",
        'name: "example\n    runs-on: ubuntu-latest\n    text"\n',
        WORKFLOW.replace("on: push", "on: ["),
        WORKFLOW.replace("check:", "check: &anchor"),
        WORKFLOW.replace("name: CI", "name: CI\u2028"),
        WORKFLOW.replace("    steps:", "    runs-on: self-hosted\n    steps:"),
    ],
)
def test_runner_text_in_scripts_strings_or_ambiguous_yaml_needs_review(
    assess, workflow
):
    note = workflow.replace("ubuntu-latest", "ubuntu-latest # an annotation")
    assert assess({FLOW: workflow}, {FLOW: note})


def test_missing_yaml_parser_retains_cost_review(assess, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "cost_equivalence._SYSTEM_PYTHON",
        str(tmp_path / "missing-python"),
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "yaml", None)
    note = WORKFLOW.replace("ubuntu-latest", "ubuntu-latest # annotation")
    assert assess({FLOW: WORKFLOW}, {FLOW: note})


def test_cost_equivalence_cannot_exempt_its_own_changes(assess):
    helper = "quality/cost_equivalence.py"
    assert assess({helper: "enabled = True\n"}, {helper: "enabled=True\n"}) == [
        f"{helper}: cost controls"
    ]


def test_controller_can_verify_plain_runner_without_local_yaml(assess, monkeypatch):
    # The test environment may supply yaml through PYTHONPATH, which -I ignores.
    for interpreter in (sys.executable, "/usr/bin/python3"):
        try:
            probe = subprocess.run(
                [interpreter, "-I", "-c", "import yaml"],
                env={},
                capture_output=True,
                timeout=4,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            break
    else:
        pytest.fail("The positive control needs an isolated interpreter with PyYAML")

    monkeypatch.setitem(sys.modules, "yaml", None)
    monkeypatch.setattr("cost_equivalence._SYSTEM_PYTHON", interpreter, raising=False)
    note = WORKFLOW.replace("ubuntu-latest", "ubuntu-latest # annotation")
    assert assess({FLOW: WORKFLOW}, {FLOW: note}) == []
    for source in (
        WORKFLOW.replace("    steps:", "    runs-on: self-hosted\n    steps:"),
        "run: |\n    runs-on: ubuntu-latest\n",
        WORKFLOW.replace("on: push", "on: ["),
    ):
        note = source.replace("ubuntu-latest", "ubuntu-latest # annotation")
        assert assess({FLOW: source}, {FLOW: note})
    paid = WORKFLOW.replace("ubuntu-latest", "ubuntu-latest-16-cores")
    assert assess({FLOW: WORKFLOW}, {FLOW: paid})
