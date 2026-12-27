"""A model launch counts by itself only when developers can use it right away."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.editorial_model import assess_editorial_pool
from src.editorial_scope import EXCLUSIONS, Exclusion
from src.editorial_selection import rank_assessed_candidates
from src.prepare_snapshot import PreparationEvidence

LAUNCH = "Atlas 2 is available today in the API as atlas-2, at $1 per million tokens."
ITEM = PreparationEvidence(
    "a" * 64,
    "https://example.org/atlas-2",
    datetime(2026, 12, 27, tzinfo=timezone.utc),
    LAUNCH,
    "atlas-2",
)


def assess(v2=True, **changes):
    """Return the prompt that was sent and the resulting ranking."""
    row = {
        "index": 0,
        "domain": "research-tools",
        "primary_evidence": True,
        "substantive": True,
        "experiment": 1,
        "evidence": 1,
        "project_fit": False,
        **({"exclusion": None, "support": LAUNCH[:38]} if v2 else {}),
        **changes,
    }
    message = SimpleNamespace(content=json.dumps({"assessments": [row]}), refusal=None)
    client = Mock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=message)], usage=None
    )
    assessed = assess_editorial_pool(client, (ITEM,), v2=v2)
    ranking = rank_assessed_candidates(
        [ITEM.revision], assessed, collection_complete=True
    )
    sent = client.chat.completions.create.call_args.kwargs["messages"]
    return " ".join(str(sent[-1]["content"]).split()), ranking


@pytest.mark.parametrize(
    "rule",
    [
        "A model launch qualifies by itself when the source documents that developers "
        "can use the model right away, through an API or as downloadable open weights.",
        "score its experiment at least 1",
        "A waitlist, a future date, a consumer app or subscription, or an unspecified "
        "claim of availability is not developer access.",
    ],
)
def test_prompt_states_when_a_launch_counts(rule):
    prompt, ranking = assess()
    assert rule in prompt
    assert ranking == (ITEM.revision,)


def test_generic_exclusion_no_longer_covers_usable_launches():
    assert "neither documented developer access" in EXCLUSIONS[Exclusion.MODEL]
    assert EXCLUSIONS[Exclusion.MODEL] in assess()[0]


def test_a_launch_without_access_is_still_vetoed():
    """Supported control: the exclusion wins over every positive score."""
    assert assess(exclusion="generic-model", experiment=2)[1] == ()


def test_the_older_policy_prompt_is_unchanged():
    assert "model launch" not in assess(v2=False)[0]
