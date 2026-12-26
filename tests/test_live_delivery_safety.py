"""Rules for live sending that hold without anyone reviewing the change.

The base copy of this file runs against every PR. Moving the live digest to
another sender therefore takes one PR for this rule and a second for the move.
"""

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

from src import constants

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
LIVE = "daily-news.yml"


def _text(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_exactly_one_workflow_can_send():
    senders = [path.name for path in WORKFLOWS if re.search(r"secrets\.TELEGRAM_", _text(path))]
    assert senders == [LIVE]
    # The production claim store belongs to that sender too.
    stores = [path.name for path in WORKFLOWS if re.search(r"secrets\.KV_REST_", _text(path))]
    assert stores == [LIVE]


def test_no_workflow_hands_over_all_secrets():
    for path in WORKFLOWS:
        assert not re.search(r"secrets:\s*inherit|toJSON\(\s*secrets", _text(path), re.I), path.name


def test_live_runs_never_overlap_or_cancel():
    text = _text(ROOT / ".github/workflows" / LIVE)
    assert re.search(r"^concurrency:\n(?:  .*\n)*?  cancel-in-progress: false$", text, re.M)


def test_permissions_are_declared_and_pr_code_never_runs_trusted():
    # One case for all files. A case per file would make adding a workflow
    # look like a mismatch between the base and candidate measurements.
    for path in WORKFLOWS:
        text = _text(path)
        assert re.search(r"^permissions:$", text, re.M), path.name
        if "pull_request_target" in text or "workflow_run:" in text:
            refs = re.findall(r"^\s+ref: (.+)$", text, re.M)
            assert refs and set(refs) == {"refs/heads/main"}, path.name
            assert text.count("actions/checkout@") == len(refs), path.name


def test_messages_go_to_telegram():
    assert constants.TELEGRAM_API_URL == "https://api.telegram.org/bot{token}/sendMessage"


def test_schedule_state_cannot_suppress_a_future_digest():
    state = json.loads((ROOT / "data/schedule_state.json").read_text(encoding="utf-8"))
    # The guard compares dates in Chicago, which is never ahead of UTC.
    assert date.fromisoformat(state["last_daily_date"]) <= datetime.now(timezone.utc).date()
