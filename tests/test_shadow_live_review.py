"""Offline mocked tests for the opt-in live OpenAI shadow reviewer."""

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import (
    cloud_inputs,
    cloud_operator,
    collect_digest,
    collection_runner,
    phase4_prepare,
    shadow_live_review,
    source_collection,
)
from src.phase4_schedule import CLOUD_LAST, CLOUD_START, instant
from tests.test_phase4 import DRAFT, ROW, URL, setup_run

REJECTED_ROW = dict(
    index=0,
    domain=None,
    exclusion="marketing",
    support="",
    primary_evidence=False,
    substantive=False,
    experiment=0,
    evidence=0,
    project_fit=False,
)


def _mock_openai_client(assessment_rows, draft_payload=None):
    """Fake OpenAI client returning strict V2 assessment and brief JSON."""
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        fmt = kwargs["response_format"]["json_schema"]["name"]
        if fmt == "editorial_assessments_v2":
            payload = {"assessments": assessment_rows(len(calls))}
        elif fmt == "engineering_brief_v2":
            assert draft_payload is not None
            payload = draft_payload
        else:
            raise AssertionError(f"Unexpected schema {fmt}")
        usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=40,
            total_tokens=140,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=10),
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        )
        message = SimpleNamespace(
            content=json.dumps(payload, allow_nan=False), refusal=None
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=message)],
            usage=usage,
        )

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return client, calls


@contextmanager
def _live_openai_key(key: str = "sk-test-shadow-only"):
    """Expose OPENAI_API_KEY only inside the dedicated live-review step."""
    previous = os.environ.get("OPENAI_API_KEY")
    os.environ["OPENAI_API_KEY"] = key
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("OPENAI_API_KEY", None)
        else:
            os.environ["OPENAI_API_KEY"] = previous


def _configure_live_env(monkeypatch, tmp_path, day=CLOUD_START):
    run, db = setup_run(monkeypatch)
    os.environ.update(
        GITHUB_REPOSITORY=shadow_live_review.REPO,
        PHASE4_OPERATOR="cloud",
        PHASE4_START_DATE=str(CLOUD_START),
        PHASE4_LIVE_OPENAI_ENABLED="true",
        SHADOW_KV_REST_API_TOKEN="secret",
    )
    monkeypatch.setattr(
        shadow_live_review,
        "curated_blog_adapters",
        collect_digest.curated_blog_adapters,
    )
    ledger_path = tmp_path / "digests.json"
    yesterday = day - timedelta(days=1)
    ledger_path.write_text(
        json.dumps(
            {
                "digests": [
                    {
                        "date": str(yesterday),
                        "telegram_sent": True,
                        "top_paper_id": "prior-delivered-id",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cloud_inputs, "LEDGER", ledger_path)
    monkeypatch.setattr(shadow_live_review, "LEDGER", ledger_path)
    return run, db, ledger_path


def _at(day: date, hour: int, minute: int = 0):
    return lambda: instant(day, time(hour, minute))


def test_end_to_end_live_review_through_seal_process_deliver_audit(
    monkeypatch, tmp_path
):
    run, _, _ = _configure_live_env(monkeypatch, tmp_path)
    collected = run("collect", "04:30", CLOUD_START)
    assert collected["status"] == "confirmed"
    assert len(collected["revisions"]) == 1

    client, calls = _mock_openai_client(lambda _: [dict(ROW, index=0)], DRAFT)
    with _live_openai_key():
        result = shadow_live_review.run_live_review(
            _at(CLOUD_START, 4, 38), client_factory=lambda _key: client
        )
    assert result["status"] == "published"
    assert result["day"] == str(CLOUD_START)
    assert result["revisions"] == 1
    assert result["eligible"] == 1
    assert result["assessment_calls"] == 1
    assert result["draft_calls"] == 1
    assert result["usage"] == {
        "prompt_tokens": 200,
        "completion_tokens": 80,
        "total_tokens": 280,
    }
    assert len(calls) == 2

    # Second run before seal is idempotent and makes zero extra model calls.
    with _live_openai_key():
        again = shadow_live_review.run_live_review(
            _at(CLOUD_START, 4, 42),
            client_factory=lambda _key: pytest.fail("Should not call OpenAI again"),
        )
    assert again == {"status": "existing", "day": str(CLOUD_START)}

    # Downstream cloud_operator.seal -> process -> recover -> deliver -> audit
    sealed = cloud_operator.operate("seal", _at(CLOUD_START, 4, 51))
    assert sealed["status"] == "sealed"
    assert sealed["revisions"] == 1

    for stage, hhmm in (
        ("process", "05:00"),
        ("recover", "06:30"),
        ("deliver", "07:30"),
        ("deliver", "07:45"),
    ):
        report = run(stage, hhmm, CLOUD_START)
        assert report["status"] == "eligible"
        assert report["cloud_review"] == sealed["checksum"]

    audit = cloud_operator.operate("audit", _at(CLOUD_START, 8, 19))
    assert audit["status"] == "eligible"
    assert audit["same_outcome"] is True
    assert audit["complete_coverage"] is True


def test_quiet_day_makes_zero_draft_calls_and_passes_pipeline(monkeypatch, tmp_path):
    run, _, _ = _configure_live_env(monkeypatch, tmp_path)
    assert run("collect", "04:30", CLOUD_START)["status"] == "confirmed"

    client, calls = _mock_openai_client(lambda _: [dict(REJECTED_ROW, index=0)])
    with _live_openai_key():
        result = shadow_live_review.run_live_review(
            _at(CLOUD_START, 4, 38), client_factory=lambda _key: client
        )
    assert result["status"] == "published"
    assert result["eligible"] == 0
    assert result["assessment_calls"] == 1
    assert result["draft_calls"] == 0
    assert len(calls) == 1

    sealed = cloud_operator.operate("seal", _at(CLOUD_START, 4, 51))
    assert sealed["status"] == "sealed"
    assert run("process", "05:00", CLOUD_START)["status"] == "skipped"
    assert run("deliver", "07:30", CLOUD_START)["status"] == "skipped"
    audit = cloud_operator.operate("audit", _at(CLOUD_START, 8, 19))
    assert audit["status"] == "skipped"
    assert audit["same_outcome"] is True


def test_confirmed_empty_collection_publishes_empty_inbox_with_zero_calls(
    monkeypatch, tmp_path
):
    run, _, _ = _configure_live_env(monkeypatch, tmp_path)

    def empty_adapters():
        return {"blog": lambda *_: source_collection.SourcePage((), "cursor")}

    for module in (collect_digest, phase4_prepare, shadow_live_review):
        monkeypatch.setattr(module, "curated_blog_adapters", empty_adapters)

    assert run("collect", "04:30", CLOUD_START)["status"] == "confirmed"
    with _live_openai_key():
        result = shadow_live_review.run_live_review(
            _at(CLOUD_START, 4, 38),
            client_factory=lambda _key: pytest.fail(
                "Empty pool must make 0 OpenAI calls"
            ),
        )
    assert result["status"] == "published"
    assert result["revisions"] == 0
    assert result["assessment_calls"] == 0
    assert result["draft_calls"] == 0
    assert result["usage"]["total_tokens"] == 0


def test_incomplete_empty_collection_fails_closed(monkeypatch, tmp_path):
    _configure_live_env(monkeypatch, tmp_path)
    with _live_openai_key():
        with pytest.raises(ValueError, match="incomplete coverage"):
            shadow_live_review.run_live_review(
                _at(CLOUD_START, 4, 38),
                client_factory=lambda _key: pytest.fail("Must not call OpenAI"),
            )


def test_batching_and_caps(monkeypatch, tmp_path):
    run, _, _ = _configure_live_env(monkeypatch, tmp_path)
    monkeypatch.setattr(shadow_live_review, "ASSESS_BATCH_SIZE", 2)

    def three_adapters():
        return {
            "blog": lambda *_: source_collection.SourcePage(
                tuple(
                    source_collection.SourceItem(
                        f"{URL}/{i}", collection_runner._now(), f"event-{i}"
                    )
                    for i in range(3)
                ),
                "cursor",
            )
        }

    for module in (collect_digest, phase4_prepare, shadow_live_review):
        monkeypatch.setattr(module, "curated_blog_adapters", three_adapters)

    assert run("collect", "04:30", CLOUD_START)["status"] == "confirmed"

    def batch_rows(call_num):
        if call_num == 1:
            return [dict(ROW, index=0), dict(REJECTED_ROW, index=1)]
        return [dict(REJECTED_ROW, index=0)]

    client, _ = _mock_openai_client(batch_rows, DRAFT)
    with _live_openai_key():
        result = shadow_live_review.run_live_review(
            _at(CLOUD_START, 4, 38), client_factory=lambda _key: client
        )
    assert result["revisions"] == 3
    assert result["eligible"] == 1
    assert result["assessment_calls"] == 2
    assert result["draft_calls"] == 1


def test_candidate_and_draft_caps_fail_closed(monkeypatch, tmp_path):
    run, db, _ = _configure_live_env(monkeypatch, tmp_path)
    assert run("collect", "04:30", CLOUD_START)["status"] == "confirmed"

    monkeypatch.setattr(shadow_live_review, "MAX_LIVE_CANDIDATES", 0)
    with _live_openai_key():
        with pytest.raises(ValueError, match="Candidate pool exceeds"):
            shadow_live_review.run_live_review(
                _at(CLOUD_START, 4, 38),
                client_factory=lambda _key: pytest.fail(
                    "Cap check must precede API call"
                ),
            )

    monkeypatch.setattr(shadow_live_review, "MAX_LIVE_CANDIDATES", 60)
    monkeypatch.setattr(shadow_live_review, "MAX_LIVE_DRAFTS", 0)
    client, _ = _mock_openai_client(lambda _: [dict(ROW, index=0)], DRAFT)
    with _live_openai_key():
        with pytest.raises(ValueError, match="draft cap"):
            shadow_live_review.run_live_review(
                _at(CLOUD_START, 4, 38), client_factory=lambda _key: client
            )
    assert cloud_inputs.key(CLOUD_START, "inbox") not in db


def test_guards_window_stale_ledger_and_redacted_cli(monkeypatch, tmp_path, capsys):
    run, _, ledger_path = _configure_live_env(monkeypatch, tmp_path)
    assert run("collect", "04:30", CLOUD_START)["status"] == "confirmed"

    with _live_openai_key():
        # Outside the authorized 5-day window returns inactive cleanly.
        outside = CLOUD_LAST + timedelta(days=1)
        assert shadow_live_review.run_live_review(_at(outside, 4, 38)) == {
            "status": "inactive"
        }

        # Naive clock or outside 04:30-04:50 CT fails closed.
        with pytest.raises(ValueError, match="timezone-aware"):
            shadow_live_review.run_live_review(lambda: datetime(2026, 12, 19, 10, 38))
        for hh, mm in ((4, 29), (4, 50), (5, 1)):
            with pytest.raises(ValueError, match="Outside live review window"):
                shadow_live_review.run_live_review(_at(CLOUD_START, hh, mm))

        # Forbidden credentials and invalid flags fail closed before any model call.
        for key, value in (
            ("DELIVERY_DRY_RUN", "false"),
            ("PHASE4_LIVE_OPENAI_ENABLED", "false"),
            ("PHASE4_SHADOW_ENABLED", "false"),
            ("PHASE4_OPERATOR", "local"),
            ("GITHUB_REF", "refs/heads/dev"),
            ("OPENAI_API_KEY", ""),
            ("TELEGRAM_BOT_TOKEN", "bot-secret"),
            ("KV_REST_API_URL", "https://prod.upstash.io"),
            ("SHADOW_KV_REST_READ_ONLY_TOKEN", "ro-secret"),
            ("SHADOW_KV_REST_API_URL", "http://bad"),
            ("SHADOW_REDIS_EXPECTED_IDENTITY", "wrong"),
        ):
            with monkeypatch.context() as m:
                m.setenv(key, value)
                with pytest.raises(ValueError):
                    shadow_live_review.run_live_review(
                        _at(CLOUD_START, 4, 38),
                        client_factory=lambda _key: pytest.fail("Must not call OpenAI"),
                    )

        # Stale ledger fails closed BEFORE spending OpenAI tokens.
        ledger_path.write_text(
            json.dumps(
                {
                    "digests": [
                        {
                            "date": str(CLOUD_START - timedelta(days=2)),
                            "telegram_sent": True,
                            "top_paper_id": "old",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Stale"):
            shadow_live_review.run_live_review(
                _at(CLOUD_START, 4, 38),
                client_factory=lambda _key: pytest.fail(
                    "Stale ledger must spend 0 tokens"
                ),
            )

        # CLI main() redacts all errors and never echoes secrets.
        assert shadow_live_review.main() == 1
        out = capsys.readouterr().out
        assert json.loads(out) == {"status": "unavailable"}
        assert "sk-test-shadow-only" not in out


def test_deadline_and_conflicting_inbox_fail_closed(monkeypatch, tmp_path):
    run, db, _ = _configure_live_env(monkeypatch, tmp_path)
    assert run("collect", "04:30", CLOUD_START)["status"] == "confirmed"

    # Clock crosses 04:50 deadline during model calls -> refuse to publish.
    ticks = iter([_at(CLOUD_START, 4, 48)(), _at(CLOUD_START, 4, 50)()])
    client, _ = _mock_openai_client(lambda _: [dict(REJECTED_ROW, index=0)])
    with _live_openai_key():
        with pytest.raises(ValueError, match="deadline"):
            shadow_live_review.run_live_review(
                lambda: next(ticks), client_factory=lambda _key: client
            )

    # Concurrent writer populates inbox between read and SET NX -> fail closed.
    inbox_key = cloud_inputs.key(CLOUD_START, "inbox")

    def race_client(_key):
        db[inbox_key] = json.dumps({"concurrent": True})
        return _mock_openai_client(lambda _: [dict(REJECTED_ROW, index=0)])[0]

    with _live_openai_key():
        with pytest.raises(ValueError, match="Conflicting cloud inbox"):
            shadow_live_review.run_live_review(
                _at(CLOUD_START, 4, 38), client_factory=race_client
            )


def test_shadow_live_review_workflow_security_contract():
    path = Path(".github/workflows/shadow-live-review.yml")
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "DELIVERY_DRY_RUN: 'true'" in text
    assert "refs/heads/main" in text
    assert "PHASE4_LIVE_OPENAI_ENABLED == 'true'" in text
    assert "PHASE4_SHADOW_ENABLED == 'true'" in text
    assert "environment: digest-shadow" in text
    assert "python -m src.shadow_live_review" in text
    for forbidden in (
        "TELEGRAM",
        "contents: write",
        "actions: write",
        "secrets.KV_REST_API",
        "SHADOW_KV_REST_READ_ONLY_TOKEN",
    ):
        assert forbidden not in text
    for model_var in (
        "OPENAI_MODEL",
        "OPENAI_MODEL_RANKING",
        "OPENAI_MODEL_SUMMARY",
        "OPENAI_REASONING_EFFORT",
    ):
        assert f"{model_var}: ${{{{ vars.{model_var} }}}}" in text
