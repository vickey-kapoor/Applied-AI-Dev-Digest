"""The owner hears about a morning that ended badly, once for each kind."""

import importlib.util
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

NOW = datetime(2026, 12, 29, 13, 31, tzinfo=timezone.utc)
WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/morning.yml"


@pytest.fixture
def chat(monkeypatch):
    """An in-memory record of alerts. Tests load the module in their own body."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    sent, stored = [], {}

    def alert(status, *, broken=False):
        assert importlib.util.find_spec("src.morning_alert"), "The alert is required"
        from src import morning_alert

        def down(*_):
            raise OSError("Redis unavailable")

        monkeypatch.setattr(morning_alert, "send_alert", sent.append)
        monkeypatch.setattr(morning_alert, "kv_get_raw", down if broken else stored.get)
        monkeypatch.setattr(
            morning_alert,
            "kv_set",
            down if broken else lambda key, value, ttl: stored.update({key: value}),
        )
        morning_alert.alert(status, NOW)
        return sent

    return alert


@pytest.mark.parametrize(
    "status, says",
    [
        ("missed", "Nothing was sent, and it is too late"),
        ("ambiguous_delivery", "may or may not have reached you"),
        ("already_delivered", "was sent, but its record isn't saved"),
        ("skipped", "nothing to send"),
        ("invalid_record", "did not send the digest for 29-Dec-2026 (invalid_record)"),
        ("held", "can't tell whether"),
        ("unavailable", "can't tell whether"),
        ("", "can't tell whether"),
    ],
)
def test_alert_says_what_is_known_and_links_the_run(chat, status, says):
    (text,) = chat(status)
    assert says in text and "29-Dec-2026" in text
    assert text.endswith("Run: https://github.com/owner/repo/actions/runs/42")


def test_backup_run_repeats_no_alert_but_reports_a_new_outcome(chat):
    chat("invalid_record")
    assert len(chat("invalid_record")) == 1
    assert len(chat("missed")) == 2


def test_unavailable_redis_never_silences_an_alert(chat):
    chat("missed", broken=True)
    assert len(chat("missed", broken=True)) == 2


def test_every_outcome_that_claims_no_send_is_a_real_refusal():
    assert importlib.util.find_spec("src.morning_alert"), "The alert is required"
    from src.delivery_preflight import DeliveryRefusal
    from src.morning_alert import _KINDS
    from src.prepared_delivery import Outcome

    unsent = {status for status, kind in _KINDS.items() if kind == "not_sent"}
    assert unsent <= {
        *(refusal.value for refusal in DeliveryRefusal),
        Outcome.PROVEN_NON_DELIVERY.value,
        "archive_unsettled",
        "credentials_unavailable",
    }


def test_the_stage_hands_its_outcome_to_the_alert(tmp_path, capsys):
    assert importlib.util.find_spec("src.morning_alert"), "The alert is required"
    from src import morning

    output = tmp_path / "output"
    assert morning.main(["deliver"], {"GITHUB_OUTPUT": str(output)}) == 1
    status = json.loads(capsys.readouterr().out)["status"]
    assert output.read_text() == f"status={status}\n"


def test_only_a_failed_delivery_step_can_alert():
    assert WORKFLOW.is_file(), "The morning workflow is required"
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.count("src.morning_alert\n") == 1
    deliver = re.search(r"^  deliver:\n(.*?)^  archive:\n", text, re.M | re.S)[1]
    before, _, step = deliver.partition("      - name: Alert the owner\n")
    assert "        id: stage\n" in before
    assert step.startswith("        if: failure()\n")
    assert "DELIVERY_STATUS: ${{ steps.stage.outputs.status }}" in step
    assert re.findall(r"\brun: .*", step) == ["run: python3 -m src.morning_alert"]


def test_a_hung_delivery_fails_in_time_to_alert():
    assert WORKFLOW.is_file(), "The morning workflow is required"
    text = WORKFLOW.read_text(encoding="utf-8")
    deliver = re.search(r"^  deliver:\n(.*?)^  archive:\n", text, re.M | re.S)[1]
    job = int(re.search(r"^    timeout-minutes: (\d+)$", deliver, re.M)[1])
    before = deliver.partition("      - name: Alert the owner\n")[0]
    steps = [
        int(m) for m in re.findall(r"^        timeout-minutes: (\d+)$", before, re.M)
    ]
    assert len(steps) == 2
    assert sum(steps) + 3 <= job
