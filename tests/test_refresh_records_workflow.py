"""The records refresh runs in GitHub Actions with the morning jobs' permission."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / ".github/workflows/refresh-records.yml"


def workflow():
    assert PATH.is_file(), "The refresh workflow is required"
    return PATH.read_text(encoding="utf-8")


def test_it_starts_only_by_hand_and_never_beside_the_morning_sender():
    text = workflow()
    triggers = text.split("\non:\n")[1].split("\npermissions:\n")[0]
    assert re.findall(r"^  (\w+):", triggers, re.M) == ["workflow_dispatch"]
    assert (
        "if: vars.DIGEST_ACTIVE_SENDER != 'morning' && github.ref == 'refs/heads/main'"
        in text
    )
    assert "secrets." not in text


def test_it_saves_with_the_same_identity_and_lock_as_the_archive_stage():
    text = workflow()
    morning = (ROOT / ".github/workflows/morning.yml").read_text(encoding="utf-8")
    archive = morning.split("\n  archive:\n")[1].split("\n  archive-paused:\n")[0]
    for shared in (
        "    permissions:\n      contents: write\n",
        "      group: morning-archive\n      cancel-in-progress: false\n",
        "          GH_TOKEN: ${{ github.token }}\n",
        "          gh auth setup-git\n",
    ):
        assert shared in text and shared in archive


def test_it_previews_unless_a_state_commit_is_given():
    text = workflow()
    assert '--refresh ${STATE:+--state "$STATE"}' in text
    # The input reaches the shell only through the environment.
    assert re.findall(r".*inputs\..*", text) == ["          STATE: ${{ inputs.state }}"]
