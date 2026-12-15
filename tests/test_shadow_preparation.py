import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

_CUTOFF = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
_REVISION = "a" * 64
_URL = "https://example.org/checkpoint"
_ASSESSMENT = {
    "domain": "reliability",
    "primary_evidence": True,
    "substantive": True,
    "experiment": 2,
    "evidence": 1,
    "project_fit": False,
}
_DRAFT = {
    "what_changed": "Checkpoint support was added.",
    "how_it_works": "The runtime saves tool call identifiers.",
    "architecture": "Not stated.",
    "why_it_matters": "Completed work can be reused.",
    "limitations": "Checkpoints must be readable.",
    "experiment": "Replay with an interruption and measure completed work.",
}


@pytest.fixture
def shadow(monkeypatch, tmp_path):
    if importlib.util.find_spec("src.shadow_preparation") is None:
        return None
    from src import shadow_preparation

    monkeypatch.delenv("KV_REST_API_URL", raising=False)
    monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
    monkeypatch.setenv("SHADOW_KV_REST_API_URL", "https://shadow.example.org")
    monkeypatch.setenv("SHADOW_KV_REST_API_TOKEN", "shadow-test-token")
    fixtures = tmp_path / "responses.json"
    fixtures.write_text(
        json.dumps({_REVISION: {"assessment": _ASSESSMENT, "draft": _DRAFT}})
    )
    history = tmp_path / "history.json"
    history.write_text(
        json.dumps(
            {
                "namespace": shadow_preparation.SHADOW_NAMESPACE,
                "delivered_identities": [],
            }
        )
    )
    return shadow_preparation, fixtures, history


def _run(shadow):
    assert shadow is not None
    module, fixtures, history = shadow
    return module.run_shadow_preparation(
        _CUTOFF,
        fixture_file=fixtures,
        history_file=history,
        lease_for=timedelta(minutes=5),
        clock=lambda: _CUTOFF,
    )


def test_shadow_uses_all_expected_slots_and_recorded_responses(shadow, monkeypatch):
    assert shadow is not None
    module, _, _ = shadow
    from src.prepare_snapshot import PreparationEvidence

    def run(
        namespace,
        cutoff,
        *,
        collection_slots,
        expected_sources,
        assess,
        draft,
        read_delivered_identities,
        **kwargs,
    ):
        assert cutoff == _CUTOFF
        assert namespace == module.SHADOW_NAMESPACE
        # The pool includes slots between midnight and cutoff with no manifest.
        assert len(collection_slots) > 12
        assert collection_slots[-1] == _CUTOFF - timedelta(hours=1)
        assert expected_sources == {"blog"}
        assert os.environ["KV_REST_API_URL"] == "https://shadow.example.org"
        assert os.environ["KV_REST_API_TOKEN"] == "shadow-test-token"
        assert read_delivered_identities(namespace) == frozenset()
        evidence = PreparationEvidence(_REVISION, _URL, _CUTOFF, "source text")
        result = assess((evidence,))
        assert result[0].candidate_id == _REVISION and result[0].project_fit is False
        assert draft(evidence) == {**_DRAFT, "primary_source": _URL}
        return SimpleNamespace(
            status="ready", reason="verified", snapshot_id="fixture-snapshot"
        )

    monkeypatch.setattr(module, "curated_blog_adapters", lambda: {"blog": object()})
    monkeypatch.setattr(module, "run_preparation", run)
    summary = _run(shadow)
    assert summary["status"] == "ready"
    assert summary["mock_assessment_calls"] == summary["mock_draft_calls"] == 1
    assert "KV_REST_API_URL" not in os.environ and "KV_REST_API_TOKEN" not in os.environ
    assert "shadow-test-token" not in json.dumps(summary)


def test_shadow_cannot_use_generic_credentials_or_missing_history(shadow, monkeypatch):
    assert shadow is not None
    module, _, history = shadow
    prepare = Mock()
    monkeypatch.setattr(module, "run_preparation", prepare)
    with monkeypatch.context() as ctx:
        ctx.setenv("KV_REST_API_TOKEN", "production")
        with pytest.raises(ValueError, match="Generic Redis"):
            _run(shadow)
    with monkeypatch.context() as ctx:
        ctx.setenv("SHADOW_KV_REST_API_URL", "http://shadow.example.org")
        with pytest.raises(ValueError, match="Isolated shadow Redis"):
            _run(shadow)
    with monkeypatch.context() as ctx:
        ctx.delenv("SHADOW_KV_REST_API_TOKEN")
        with pytest.raises(ValueError, match="Isolated shadow Redis"):
            _run(shadow)

    for content in (
        "[]",
        '{"namespace":"production","delivered_identities":[]}',
        json.dumps(
            {"namespace": module.SHADOW_NAMESPACE, "delivered_identities": [" "]}
        ),
        json.dumps(
            {"namespace": module.SHADOW_NAMESPACE, "delivered_identities": None}
        ),
    ):
        history.write_text(content)
        with pytest.raises(ValueError):
            _run(shadow)
    missing = history.with_suffix(".missing")
    with pytest.raises(FileNotFoundError):
        _run((module, shadow[1], missing))
    prepare.assert_not_called()


def test_shadow_fixture_does_not_fabricate_assessments_or_summaries(shadow):
    assert shadow is not None
    module, fixture_file, _ = shadow
    from src.prepare_snapshot import PreparationEvidence

    evidence = PreparationEvidence(_REVISION, _URL, _CUTOFF, "source text")
    responses = module._RecordedResponses(fixture_file)
    unknown = PreparationEvidence("b" * 64, _URL, _CUTOFF, "source text")
    with pytest.raises(ValueError, match="matching recorded"):
        responses.assess((unknown,))

    fixtures = [
        ({"assessment": {}}, "assessment", responses.assess),
        (
            {"assessment": {**_ASSESSMENT, "primary_evidence": False}},
            "Contradictory",
            responses.assess,
        ),
        ({"assessment": _ASSESSMENT}, "brief draft", responses.draft),
    ]
    for record, expected, call in fixtures:
        responses._fixtures = {_REVISION: record}
        with pytest.raises(ValueError, match=expected):
            call((evidence,) if call == responses.assess else evidence)


@pytest.mark.parametrize("fails", [False, True])
def test_shadow_cli_outputs_only_redacted_result(shadow, monkeypatch, capsys, fails):
    assert shadow is not None
    module, fixtures, history = shadow
    run = Mock(return_value={"status": "skipped", "reason": "empty_collection"})
    if fails:
        run.side_effect = RuntimeError("secret failure detail")
    monkeypatch.setattr(module, "run_shadow_preparation", run)
    monkeypatch.setattr(
        "sys.argv",
        [
            "shadow_preparation",
            "--cutoff",
            "2026-12-15T05:00:00-06:00",
            "--fixtures",
            str(fixtures),
            "--history",
            str(history),
            "--lease-minutes",
            "5",
        ],
    )
    result = module.main()
    payload = json.loads(capsys.readouterr().out)
    assert result == int(fails)
    assert payload == (
        {"status": "failed", "reason": "shadow_preparation_unavailable"}
        if fails
        else run.return_value
    )


@pytest.mark.parametrize(
    "cutoff",
    ["2026-12-15T05:00:00", "2026-12-15T05:00:00-05:00", "2026-03-08T02:30:00-06:00"],
)
def test_shadow_cli_rejects_missing_or_wrong_chicago_offset(
    shadow, monkeypatch, capsys, cutoff
):
    assert shadow is not None
    module, fixtures, history = shadow
    prepare = Mock()
    monkeypatch.setattr(module, "run_shadow_preparation", prepare)
    monkeypatch.setattr(
        "sys.argv",
        [
            "shadow_preparation",
            "--cutoff",
            cutoff,
            "--fixtures",
            str(fixtures),
            "--history",
            str(history),
            "--lease-minutes",
            "5",
        ],
    )
    assert module.main() == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    prepare.assert_not_called()
