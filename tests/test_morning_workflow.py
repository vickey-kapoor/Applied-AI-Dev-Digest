"""The morning workflow can run only when it is selected, with least privilege."""

import re
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / ".github/workflows/morning.yml"


def jobs():
    assert PATH.is_file(), "The morning workflow is required"
    text = PATH.read_text(encoding="utf-8")
    parts = re.split(r"^  ([\w-]+):$", text.partition("\njobs:\n")[2], flags=re.M)
    return text, dict(zip(parts[1::2], parts[2::2], strict=True))


def test_one_job_for_each_stage_and_no_schedule():
    from src import morning

    text, found = jobs()
    assert list(found) == [*morning.STAGES, "archive-paused"]
    assert re.search(r"options: \[(.+)\]", text)[1].split(", ") == list(morning.STAGES)
    assert not re.search(
        r"^\s*(schedule|push|pull_request\w*|workflow_run):", text, re.M
    )
    assert "secrets." not in text.partition("\njobs:\n")[0]


@pytest.mark.parametrize(
    "stage", ["collect", "prepare", "recover", "deliver", "archive"]
)
def test_stage_is_gated_and_holds_only_its_own_credentials(stage):
    from src import morning

    body = jobs()[1][stage]
    assert re.search(r"^    if: (.+)$", body, re.M)[1] == (
        "vars.DIGEST_ACTIVE_SENDER == 'morning' && github.ref == 'refs/heads/main'"
        f" && inputs.stage == '{stage}'"
    )
    names = set(re.findall(r"^          ([A-Z_]+): ", body, re.M))
    everything = set().union(*morning._NEEDED.values())
    assert names & everything == morning._NEEDED[stage] - {
        "SHADOW_GITHUB_RELEASES_TOKEN"
    }
    assert {"KV_REST_API_URL", "KV_REST_API_TOKEN", "DIGEST_ACTIVE_SENDER"} <= names
    budgets = {"DIGEST_DAILY_MODEL_BUDGET_USD", "DIGEST_MONTHLY_MODEL_BUDGET_USD"}
    assert names & budgets == (budgets if stage in morning._PAID_STAGES else set())
    assert "secrets.SHADOW_" not in body and "cancel-in-progress: false" in body
    assert f"python -m src.morning {stage}\n" in body


def test_records_can_be_finished_while_every_sender_is_paused():
    """A rollback stops the senders first and settles the archive afterwards."""
    found = jobs()[1]
    assert (
        found.get("archive-paused", "").rstrip()
        == found["archive"]
        .replace("== 'morning'", "== 'paused'")
        .partition("\n  #")[0]
        .rstrip()
    )


def test_paid_stages_outlast_their_lease():
    from src.morning_prepare import PREPARE_LEASE, RECOVER_LEASE

    for stage, lease in (("prepare", PREPARE_LEASE), ("recover", RECOVER_LEASE)):
        minutes = int(re.search(r"timeout-minutes: (\d+)", jobs()[1][stage])[1])
        assert minutes * 60 > lease.total_seconds()
