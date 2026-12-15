import importlib.util
import json
from datetime import datetime
from pathlib import Path

import pytest

_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "final_selection_v1.json").read_text()
)


def _selector():
    # The frozen comparison intentionally executes new feature tests on main.
    assert importlib.util.find_spec("src.editorial_selection") is not None
    from src import editorial_selection

    return editorial_selection


@pytest.mark.parametrize("case", _CASES, ids=[case["id"] for case in _CASES])
def test_final_selection(case):
    selection = _selector()
    assessments = [
        selection.EditorialAssessment(
            **{
                **record,
                "domain": selection.Domain(record["domain"])
                if record["domain"]
                else None,
                "published_at": datetime.fromisoformat(record["published_at"]),
            }
        )
        for record in case["assessments"]
    ]
    args = (case["candidate_ids"], assessments)
    kwargs = {"collection_complete": case["collection_complete"]}
    if "error" in case:
        with pytest.raises(ValueError, match=case["error"]):
            selection.rank_assessed_candidates(*args, **kwargs)
    else:
        assert selection.rank_assessed_candidates(*args, **kwargs) == tuple(
            case["expected"]
        )
        assert selection.rank_assessed_candidates(
            *args[:1], assessments[::-1], **kwargs
        ) == tuple(case["expected"])


@pytest.mark.parametrize(
    "overrides",
    [
        {"candidate_id": " "},
        {"published_at": datetime(2026, 12, 1)},
        {"domain": "unrecognized"},
        {"primary_evidence": 1},
        {"experiment": True},
        {"evidence": 3},
    ],
)
def test_invalid_editorial_assessment(overrides):
    selection = _selector()
    with pytest.raises(ValueError):
        selection.EditorialAssessment(
            **(
                {
                    "candidate_id": "a",
                    "domain": selection.Domain.RELIABILITY,
                    "primary_evidence": True,
                    "substantive": True,
                    "experiment": 1,
                    "evidence": 1,
                    "project_fit": False,
                    "published_at": datetime.fromisoformat("2026-12-01T00:00:00Z"),
                }
                | overrides
            )
        )
