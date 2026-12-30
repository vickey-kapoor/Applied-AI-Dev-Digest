"""The owner decides on cost and on who approves it, and hears about other merge rules."""

import ast
import json
from pathlib import Path
from unittest.mock import patch

import enforce
import pytest
from plan import POLICY, ROOT
from routine import costs, merge_rules

COST = POLICY["cost"]
FLOW = ".github/workflows/any.yml"


def edit(path, *lines):
    return "\n".join([f"diff --git a/{path} b/{path}", "@@ -1 +1 @@", *lines]) + "\n"


def reader(diff, *names):
    return lambda *args: "\0".join(names) if "--name-only" in args else diff


@pytest.mark.parametrize(
    "name",
    [
        "quality/policy.json",
        "quality/history.py",
        "quality/report.py",
        "quality/reviews.py",
        "quality/measure.py",
        "quality/docs_scope.py",
        "quality/docs_report.py",
        "quality/test_enforce.py",
        ".github/workflows/quality.yml",
        ".github/workflows/ci.yml",
    ],
)
def test_other_merge_rules_do_not_need_the_owner_but_are_announced(name):
    diff = edit(name, "+changed = True")
    assert costs(diff, COST) == []
    assert merge_rules("base", "head", reader(diff, name)) == [name]


@pytest.mark.parametrize("name", COST)
def test_every_owner_file_still_needs_the_owner(name):
    assert (ROOT.parent / name).is_file()
    assert costs(edit(name, "+changed = True"), COST)


@pytest.mark.parametrize(
    "path, line",
    [
        (FLOW, "+  statuses: write"),
        (FLOW, "+  statuses:"),
        (FLOW, '+  "checks": write'),
        (FLOW, "+permissions: write-all"),
        (FLOW, "+          TOKEN: ${{ secrets.MERGE_TOKEN }}"),
        (FLOW, "+    environment: merge-automation"),
        (FLOW, "+    environment: ${{ inputs.where }}"),
        (FLOW, "+    environment:"),
        (FLOW, "-    environment: cost-approval"),
        ("quality/other.py", '+token = os.environ["MERGE_TOKEN"]'),
        ("quality/publication_pr.py", "+    as_owner(command)"),
    ],
)
def test_a_new_way_to_act_as_the_owner_needs_the_owner(path, line):
    assert costs(edit(path, line), COST) == [f"{path}: who can approve"]


@pytest.mark.parametrize(
    "line",
    [
        "+  contents: read",
        "+    environment: digest-shadow",
        "+      - name: Run the checks",
        "+# MERGE_TOKEN is not used here",
    ],
)
def test_ordinary_workflow_lines_stay_automatic(line):
    assert costs(edit(FLOW, line), COST) == []


def test_an_owner_file_may_change_a_version_but_not_the_dependency():
    flow, old = (
        ".github/workflows/recheck-quality.yml",
        f"-      - uses: actions/checkout@{'a' * 40}",
    )
    assert (
        costs(edit(flow, old, f"+      - uses: actions/checkout@{'b' * 40}"), COST)
        == []
    )
    for lines in (
        [old, f"+      - uses: other/checkout@{'b' * 40}"],
        [old],
        [old.replace("-", "+", 1)],
    ):
        assert costs(edit(flow, *lines), COST) == [f"{flow}: cost controls"]


def test_ordinary_work_is_not_announced():
    names = (
        "src/telegram_sender.py",
        "quality/README.md",
        "quality/lessons.json",
        "quality/contracts/a.json",
        "quality/publication_pr.py",
    )
    diff = "".join(edit(name, "+x") for name in names)
    assert merge_rules("base", "head", reader(diff, *names)) == []
    bump = edit("quality/tools.txt", "-ruff==0.14.10", "+ruff==0.17.8")
    assert merge_rules("base", "head", reader(bump, "quality/tools.txt")) == []
    # Another dependency is a new rule, not a new version.
    flow, sha = ".github/workflows/quality.yml", "a" * 40
    swap = edit(
        flow,
        f"-      - uses: actions/checkout@{sha}",
        f"+      - uses: other/checkout@{sha}",
    )
    assert merge_rules("base", "head", reader(swap, flow)) == [flow]
    # A deleted empty file or a mode change has no lines.
    assert merge_rules("base", "head", reader("", "quality/gone.py")) == [
        "quality/gone.py"
    ]


def test_owner_files_take_nothing_new_from_files_anyone_may_change():
    """What the owner's files import from the others, reviewed once.

    A new entry must not decide spending, the approval or which heads it covers.
    """
    allowed = {
        ("routine", "history", "fingerprint"),  # Names a test in the lesson check.
        ("plan", "history", "previous"),  # The checklist before work.
        ("archive", "history", "receipt"),
        ("archive", "docs_report", "validate_inputs"),
        ("archive", "correction", "check_bundle"),
        ("enforce", "correction", None),  # Can only add protection.
        ("recheck", "correction", None),
        ("enforce", "docs_scope", "docs_paths"),
        ("enforce", "docs_report", "verify_ci"),
        ("enforce", "report", "review"),  # The Codex review.
        ("recheck", "report", "review"),
    }
    owned = {
        Path(name).stem
        for name in COST
        if name.startswith("quality/") and name.endswith(".py")
    }
    local = {path.stem for path in ROOT.glob("*.py")}
    found = set()
    for name in owned:
        for node in ast.walk(
            ast.parse((ROOT / f"{name}.py").read_text(encoding="utf-8"))
        ):
            if isinstance(node, ast.ImportFrom):
                found |= {(name, node.module, item.name) for item in node.names}
            elif isinstance(node, ast.Import):
                found |= {(name, item.name, None) for item in node.names}
    assert {row for row in found if row[1] in local - owned} == allowed


RECORD = dict(
    pr=7,
    head="a" * 40,
    base="b" * 40,
    candidate="c" * 40,
    run=1,
    attempt=2,
    policy=POLICY["version"],
    gates={f"G0{i}": "PASS" for i in range(1, 9)},
    failed=[],
    counts=[{}, {"passed": 1}],
    coverage=[90, 90],
    metrics={"ranker": [6, 6]},
    digests={"base.json": "a", "candidate.json": "b"},
)


def accept(files, protected=False, broken=None, mode="merge"):
    """The order of GitHub writes when the controller accepts one PR."""
    order = []
    report = dict(
        decision="PASS",
        contract=None,
        scope=dict(owner_review=protected),
        history=dict(status="PASS", escalate=False),
    )

    def alert(repo, name, body):
        order.append((name, body["inputs"]["message"]))
        if broken:
            raise broken

    with (
        patch(
            "enforce.send", side_effect=lambda path, body: order.append(body["state"])
        ),
        patch("enforce.enroll", side_effect=lambda *args: order.append("enrolled")),
        patch("enforce.api", return_value=dict(run_attempt=2, conclusion="success")),
        patch("enforce.strict", return_value=True),
        patch("enforce.current", return_value={}),
        patch("enforce.inspect_tree", return_value=protected),
        patch("enforce.owner_approved", return_value=True),
        patch("enforce.merge_rules", return_value=files),
        patch("enforce.dispatch", side_effect=alert),
    ):
        try:
            enforce.enforce(
                report,
                RECORD,
                dict(event="pull_request", conclusion="success"),
                "org/repo",
                mode,
            )
        except RuntimeError:
            order.append("raised")
    return order


def test_a_merge_rule_change_is_announced_before_it_can_merge():
    files = [f"quality/{name}.py" for name in "abcdefg"]
    pending, enrolled, (workflow, message), success = accept(files)
    assert (pending, enrolled, workflow, success) == (
        "pending",
        "enrolled",
        "owner-alert.yml",
        "success",
    )
    assert "PR #7 changes merge rules" in message and "and 2 more" in message
    assert (
        message.endswith("https://github.com/org/repo/pull/7") and len(message) < 1000
    )
    assert accept(["quality/" + "x" * 5000])[2][1].endswith("/pull/7")
    # Without auto-merge someone could still merge it by hand.
    assert accept(files, mode="check") == [pending, (workflow, message), success]
    # Without the notice it does not merge. The recheck tries again.
    assert accept(files, broken=RuntimeError("no alert"))[-2:] == ["failure", "raised"]


def test_nothing_is_announced_when_the_owner_approved_or_no_rule_changed():
    assert (
        accept([])
        == accept(["quality/a.py"], protected=True)
        == ["pending", "enrolled", "success"]
    )


def test_the_controller_jobs_may_start_the_alert():
    for name in ("archive-quality", "recheck-quality", "approve-cost"):
        assert (
            "\n  actions: write\n"
            in (ROOT.parent / f".github/workflows/{name}.yml").read_text()
        )
    assert set(json.loads((ROOT / "owner_files.json").read_text())) == set(COST)
