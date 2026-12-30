"""The 07:30 delivery runs the code that prepared the brief at 05:00."""

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.morning_support import World

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/morning.yml"


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def git(root, *args):
    command = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
    return subprocess.check_output([*command, *args], text=True).strip()


def commit(root, text):
    (root / "code").write_text(text)
    git(root, "add", "code")
    git(root, "commit", "-qm", text)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q")
    return root


def record(world):
    from src.morning import NAMESPACE
    from src.preparation_state import read_preparation

    return read_preparation(NAMESPACE, world.day)


def change(world, **fields):
    """Alter the stored record as a different preparation would have."""
    (key,) = [k for k in world.redis.values if k.startswith("preparation:")]
    stored = {**json.loads(world.redis.values[key]), **fields}
    world.redis.values[key] = json.dumps(stored)


def selector():
    assert importlib.util.find_spec("src.prepared_commit"), "The step is required"
    from src import prepared_commit

    return prepared_commit


def test_a_ready_brief_records_the_code_that_prepared_it(world, monkeypatch):
    from src import morning_prepare

    # The merge check runs the tests from a copy without git history.
    monkeypatch.setattr(
        morning_prepare, "current_commit", lambda: "a" * 40, raising=False
    )
    world.ready()
    assert record(world).get("code_commit") == "a" * 40


def test_a_later_merge_does_not_change_the_delivery_code(world, checkout):
    step = selector()
    world.ready()
    prepared = commit(checkout, "old")
    merged = commit(checkout, "new")
    assert step.current_commit(checkout) == merged
    change(world, code_commit=prepared)
    assert step.use_prepared_commit(world.utc(), checkout) == {"code": prepared}
    assert (checkout / "code").read_text() == "old"


def test_code_outside_main_is_never_used(world, checkout, monkeypatch, capsys):
    step = selector()
    world.ready()
    main = commit(checkout, "main")
    git(checkout, "checkout", "-q", "--orphan", "other")
    change(world, code_commit=commit(checkout, "unmerged"))
    git(checkout, "checkout", "-q", "--detach", main)
    with pytest.raises(subprocess.CalledProcessError):
        step.use_prepared_commit(world.utc(), checkout)
    assert git(checkout, "rev-parse", "HEAD") == main

    def refuse(_):
        return step._git(checkout, "merge-base", "--is-ancestor", "other", main)

    monkeypatch.setattr(step, "use_prepared_commit", refuse)
    step.main()
    report = json.loads(capsys.readouterr().out)
    assert report["code"] == "main" and "CalledProcessError" in report["reason"]


def test_without_a_usable_record_delivery_stays_on_main(world, checkout):
    step = selector()
    main = commit(checkout, "main")
    assert step.use_prepared_commit(world.utc(), checkout)["reason"] == "no_ready_brief"
    world.ready()
    for value in (None, "", "main", "--help", 7):
        change(world, code_commit=value)
        report = step.use_prepared_commit(world.utc(), checkout)
        assert report == {"code": "main", "reason": "no_recorded_commit"}
    assert git(checkout, "rev-parse", "HEAD") == main


def test_a_missing_git_leaves_the_record_without_a_commit(world, tmp_path):
    assert selector().current_commit(tmp_path / "nowhere") is None


def test_delivery_selects_the_code_before_it_installs_or_runs_anything():
    text = WORKFLOW.read_text(encoding="utf-8")
    deliver = re.search(r"^  deliver:\n(.*?)^  archive:\n", text, re.M | re.S)[1]
    runs = re.findall(r"run: (?:\|\n +)?(.+)", deliver)
    assert runs[:2] == [
        # A slow lookup must not cost the day, or the time left for the alert.
        "timeout 60 python3 -m src.prepared_commit || echo 'Delivery stays on main'",
        "python -m pip install -r requirements.txt",
    ]
    assert "          fetch-depth: 0\n" in deliver
    assert text.count("src.prepared_commit") == 1


def test_the_step_needs_no_installed_package():
    """It runs before the installation, on Python without site packages."""
    selector()
    command = ["python3", "-S", "-c", "import src.prepared_commit"]
    subprocess.run(command, check=True, cwd=WORKFLOW.parents[2])
