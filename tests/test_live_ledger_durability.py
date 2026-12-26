"""Replay the daily workflow's shell steps against a disposable git remote.

The failures covered here lived between the steps, not inside one function:
a message was sent and its record then failed to reach main (24 and 25 Dec),
or a queued run acted on the commit it was created at (19 Dec). The replay
executes the real steps in order, with stand-ins for the pipeline, Redis,
pip and gh. Nothing here opens a network connection.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/daily-news.yml"
PASSING = "def test_app():\n    assert True\n"
FAILING = "def test_app():\n    assert False, 'expired calendar fixture'\n"
# Passes on main as it stands and fails once today's record is added.
FAILS_ON_NEW_DATA = (
    "import json\n\n\ndef test_app():\n"
    "    with open('data/digests.json') as f:\n"
    "        assert not json.load(f)['digests']\n"
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="replays the workflow's bash steps"
)

# Stands in for main.py: counts each paid run, takes the daily lock when it
# sends, and writes the fields the publisher validates.
PIPELINE = """
import json, os, pathlib, subprocess
from src.schedule_guard import now_local
world = pathlib.Path(os.environ["WORLD"])
with open(world / "ranked", "a") as f:
    f.write("x")
sent = os.environ["OUTCOME"] == "sent"
if sent:
    (world / "lock").touch(exist_ok=False)
    with open(world / "messages", "a") as f:
        f.write("x")
path = pathlib.Path("data/digests.json")
data = json.loads(path.read_text())
data["digests"].insert(0, {"local_date": now_local().date().isoformat(),
    "workflow_run_id": os.environ["GITHUB_RUN_ID"], "telegram_sent": sent})
path.write_text(json.dumps(data, indent=2))
if (world / "during_send").exists():
    subprocess.run(["bash", "-e", str(world / "during_send")], check=True)
"""

SHIM = """#!/bin/bash
case "$*" in
  "main.py") exec "{python}" "$WORLD/pipeline.py" ;;
  "-m src.digest_claim check") if [ -e "$WORLD/lock" ]; then echo false; else echo true; fi ;;
  "-m pip "*) exit 0 ;;
  *) exec "{python}" "$@" ;;
esac
"""


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _steps():
    """Yield (name, id, condition, script) for every `run` step, in order."""
    text = WORKFLOW.read_text(encoding="utf-8")
    for part in re.split(r"\n(?=      - name:)", text)[1:]:
        block = re.search(r"\n        run: \|\n((?:          .*(?:\n|$)|\s*\n)+)", part)
        line = re.search(r"\n        run: (?!\|)(.+)", part)
        if not (block or line):
            continue
        fields = [
            re.search(rf"(?:^|\n) +(?:- )?{key}: (.+)", part)
            for key in ("name", "id", "if")
        ]
        script = re.sub(r"(?m)^ {10}", "", block.group(1)) if block else line.group(1)
        yield (*(f.group(1) if f else "" for f in fields), script)


def _holds(condition, values):
    for clause in condition.split(" && ") if condition else []:
        left, operator, right = clause.split(" ")
        if (values.get(left, "") == right.strip("'")) != (operator == "=="):
            return False
    return True


class World:
    def __init__(self, tmp_path):
        self.path = tmp_path
        self.origin = tmp_path / "origin.git"
        self.seed = tmp_path / "seed"
        shims = tmp_path / "bin"
        shims.mkdir()
        for name in ("python", "python3"):
            (shims / name).write_text(SHIM.format(python=sys.executable))
        for name in ("gh", "pip", "sleep"):
            (shims / name).write_text("#!/bin/bash\nexit 0\n")
        for shim in shims.iterdir():
            shim.chmod(0o755)
        (tmp_path / "pipeline.py").write_text(PIPELINE)
        ignore = shutil.ignore_patterns("__pycache__", "test_*.py")
        for name in ("src", "quality"):
            shutil.copytree(ROOT / name, self.seed / name, ignore=ignore)
        (self.seed / "data").mkdir()
        (self.seed / "data/digests.json").write_text('{"digests": []}')
        (self.seed / "data/schedule_state.json").write_text("{}")
        (self.seed / "tests").mkdir()
        (self.seed / "tests/test_app.py").write_text(PASSING)
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(self.seed, "init", "-q", "-b", "main")
        _git(self.seed, "remote", "add", "origin", str(self.origin))
        self.merge("seed")

    def merge(self, message):
        _git(self.seed, "add", "-A")
        _git(self.seed, "commit", "-q", "-m", message)
        _git(self.seed, "push", "-q", "origin", "main")

    def suite(self, source):
        (self.seed / "tests/test_app.py").write_text(source)
        self.merge("change the suite")

    def checkout(self, run):
        """What actions/checkout does: the commit the run was created at."""
        work = self.path / f"run-{run}"
        _git(self.path, "clone", "-q", str(self.origin), str(work))
        return work

    def run(self, run, outcome, *, work=None, ref="main", force="false"):
        """Return the name of the step that failed the job, or None."""
        work = work or self.checkout(run)
        output = self.path / f"output-{run}"
        env = {
            "PATH": f"{self.path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.path),
            "PYTHONPATH": str(work),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DAILY_TARGET_HOUR": "0",
            "WORLD": str(self.path),
            "OUTCOME": outcome,
            "GITHUB_REF": f"refs/heads/{ref}",
            "GITHUB_REF_NAME": ref,
            "GITHUB_RUN_ID": run,
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": "example/digest",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(self.path / "summary"),
        }
        values = {"github.event_name": "workflow_dispatch"}
        for name, step_id, condition, script in _steps():
            if name in ("Validate secrets", "Annotate on failure"):
                continue
            if not _holds(condition, values):
                continue
            script = script.replace("${{ inputs.force }}", force)
            assert "${{" not in script, name
            output.write_text("")
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                check=False,
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            print(
                f"[{run}] {name}: {result.returncode}\n{result.stdout}{result.stderr}"
            )
            if result.returncode:
                return name
            for line in output.read_text().splitlines():
                key, _, value = line.partition("=")
                values[f"steps.{step_id}.outputs.{key}"] = value
        return None

    def count(self, name):
        path = self.path / name
        return len(path.read_text()) if path.exists() else 0

    def staged(self):
        names = _git(self.origin, "for-each-ref", "--format=%(refname:short)")
        return [name for name in names.splitlines() if name.startswith("digest-stage/")]

    def records(self, ref="main"):
        data = json.loads(_git(self.origin, "show", f"{ref}:data/digests.json"))
        return [d["workflow_run_id"] for d in data["digests"]]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_a_healthy_run_sends_once_and_publishes(world):
    """Control: the normal day is unchanged and leaves no staging branch."""
    assert world.run("1", "sent") is None
    assert world.count("messages") == 1
    assert world.records() == ["1"]
    assert world.staged() == []


def test_a_broken_suite_stops_the_run_before_anything_is_spent(world):
    """24 and 25 Dec: the suite failed only after Telegram had the message."""
    world.suite(FAILING)
    assert world.run("1", "sent") is not None
    assert (world.count("ranked"), world.count("messages")) == (0, 0)


def test_a_record_is_kept_when_the_suite_rejects_the_new_data(world):
    """A failure the pre-send gate cannot foresee must still leave a record,
    and must not put unverified data on main."""
    world.suite(FAILS_ON_NEW_DATA)
    assert world.run("1", "sent") == "Commit and push data"
    assert world.count("messages") == 1
    assert world.records() == []
    assert [world.records(ref) for ref in world.staged()] == [["1"]]


def test_a_staged_abstention_closes_the_day(world):
    """25 Dec: every later run repeated the paid ranking."""
    world.suite(FAILS_ON_NEW_DATA)
    assert world.run("1", "abstained") == "Commit and push data"
    assert world.run("2", "sent") is None
    assert (world.count("ranked"), world.count("messages")) == (1, 0)


def test_an_older_staged_record_does_not_close_today(world):
    """Control: only today's staged outcome counts."""
    work = world.checkout("old")
    (work / "data/schedule_state.json").write_text('{"last_daily_date": "2026-01-01"}')
    _git(work, "commit", "-q", "-a", "-m", "old")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/digest-stage/0-old")
    assert world.run("1", "sent") is None
    assert world.count("messages") == 1


def test_a_queued_run_sees_the_abstention_that_finished_while_it_waited(world):
    """19 Dec: the queued run used its creation commit, sent, then conflicted."""
    queued = world.checkout("2")
    assert world.run("1", "abstained") is None
    assert world.run("2", "sent", work=queued) is None
    assert (world.count("ranked"), world.count("messages")) == (1, 0)
    assert world.records() == ["1"]


def test_force_can_still_retry_an_abstention_but_never_a_send(world):
    """Control: a person may ask again; the daily lock still applies."""
    assert world.run("1", "abstained") is None
    assert world.run("2", "sent", force="true") is None
    assert world.run("3", "sent", force="true") is None
    assert world.count("messages") == 1


def test_a_merge_during_the_send_is_rebased_and_leaves_no_staging_branch(world):
    (world.path / "during_send").write_text(
        f"cd '{world.seed}'\necho note > note.md\ngit add note.md\n"
        "git -c user.name=t -c user.email=t@example.invalid commit -q -m note\n"
        "git push -q origin main\n"
    )
    assert world.run("1", "sent") is None
    assert world.records() == ["1"]
    assert world.staged() == []


def test_a_conflicting_history_change_keeps_both_records(world):
    """A conflict is left for a person. Neither side overwrites the other."""
    (world.path / "during_send").write_text(
        f"cd '{world.seed}'\n"
        """echo '{"digests": [{"workflow_run_id": "repair"}]}' > data/digests.json\n"""
        "git -c user.name=t -c user.email=t@example.invalid commit -q -a -m repair\n"
        "git push -q origin main\n"
    )
    assert world.run("1", "sent") == "Commit and push data"
    assert world.records() == ["repair"]
    assert [world.records(ref) for ref in world.staged()] == [["1"]]


def test_a_run_from_another_branch_cannot_send_what_it_cannot_record(world):
    _git(world.seed, "push", "-q", "origin", "main:refs/heads/feature")
    work = world.checkout("1")
    _git(work, "checkout", "-q", "feature")
    assert world.run("1", "sent", work=work, ref="feature") is not None
    assert (world.count("ranked"), world.count("messages")) == (0, 0)
