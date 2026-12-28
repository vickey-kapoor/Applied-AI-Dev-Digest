"""Claude can send the owner an urgent alert, and nothing else, on demand."""

import re
import runpy
from pathlib import Path

import pytest

from src import owner_alert

ROOT = Path(__file__).resolve().parents[1]


def _workflow():
    path = ROOT / ".github/workflows/owner-alert.yml"
    assert path.exists(), "the alert workflow is missing"
    return path.read_text(encoding="utf-8")


def test_it_only_starts_on_request():
    triggers = _workflow().split("\non:\n")[1].split("\npermissions:\n")[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["workflow_dispatch"]


def test_the_message_never_reaches_a_script():
    text = _workflow()
    assert re.findall(r".*inputs\..*", text) == [
        "          ALERT_TEXT: ${{ inputs.message }}"
    ]
    assert re.findall(r"- run: (.+)", text) == ["python3 -m src.owner_alert"]


def test_the_job_can_only_read_the_repository():
    assert re.findall(r"^permissions:\n((?:  .+\n)+)", _workflow(), re.MULTILINE) == [
        "  contents: read\n"
    ]


def test_the_command_refuses_a_missing_message(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "7")
    monkeypatch.delenv("ALERT_TEXT", raising=False)
    with pytest.raises(RuntimeError, match="between 1 and"):
        runpy.run_path(owner_alert.__file__, run_name="__main__")
