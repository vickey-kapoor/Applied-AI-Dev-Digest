import hashlib
import importlib.util

import pytest

_SOURCE = "https://example.org/engineering/tool-recovery"
_EVIDENCE = "Checkpoint state includes tool call identifiers and retry status. State uses a 64 GB disk."
_REVISION = "b" * 64
_DRAFT = {
    "what_changed": "A runtime now resumes from a checkpoint.",
    "how_it_works": "The runtime reloads saved tool call identifiers.",
    "architecture": "Not stated.",
    "why_it_matters": "A replay can avoid resubmitting completed work.",
    "limitations": "Retries still depend on the checkpoint being readable.",
    "experiment": "Compare retries with and without the checkpoint *after* an interruption.",
    "primary_source": _SOURCE,
}


def _prepare(draft, **overrides):
    assert importlib.util.find_spec("src.prepared_brief") is not None
    from src.prepared_brief import prepare_brief

    return prepare_brief(
        draft,
        **(
            {
                "verified_primary_source": _SOURCE,
                "evidence_revision": _REVISION,
                "evidence_text": _EVIDENCE,
            }
            | overrides
        ),
    )


def test_prepare_renders_seven_fields_and_binds_payload_to_primary_evidence():
    brief = _prepare(_DRAFT)
    assert brief.payload.count("\n\n") == 6
    assert brief.payload.split("\n\n")[-1] == f"*Primary source*\n{_SOURCE}"
    assert "*Experiment to try (proposed)*" in brief.payload
    assert r"\*after\*" in brief.payload
    assert brief.payload_sha256 == hashlib.sha256(brief.payload.encode()).hexdigest()
    assert brief.primary_source == _SOURCE and brief.evidence_revision == _REVISION
    assert _prepare(dict(reversed(list(_DRAFT.items())))) == brief
    _prepare(_DRAFT | {"architecture": "State uses a 64 GB disk."})


@pytest.mark.parametrize(
    "draft, overrides, error",
    [
        (None, {}, "exactly seven"),
        ({**_DRAFT, "extra_topic": "Something else"}, {}, "exactly seven"),
        ({**_DRAFT, "limitations": ""}, {}, "contain text"),
        ({**_DRAFT, "how_it_works": "Not stated."}, {}, "editorial detail"),
        (_DRAFT, {"evidence_revision": "missing"}, "stored evidence"),
        (_DRAFT, {"evidence_text": ""}, "stored evidence"),
        (
            {**_DRAFT, "primary_source": "https://example.org/unrelated"},
            {},
            "verified primary",
        ),
        (
            {**_DRAFT, "primary_source": "https://localhost/"},
            {"verified_primary_source": "https://localhost/"},
            "public name",
        ),
        ({**_DRAFT, "architecture": "State uses a 999 GB disk."}, {}, "unsupported"),
        ({**_DRAFT, "limitations": "word " * 1500}, {}, "single-message"),
    ],
)
def test_prepare_rejects_invalid_or_unverified_brief(draft, overrides, error):
    with pytest.raises(ValueError, match=error):
        _prepare(draft, **overrides)
