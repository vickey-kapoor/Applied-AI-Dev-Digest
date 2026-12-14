"""Dedicated regression suite for PR #84 independent review & Codex blockers.

Covers:
1. P0 — Ambiguous delivery + Redis persistence failure + default-locked atomic CAS claims
2. P0 — Max 1 topic/day enforcement across scheduled, forced, and direct runs + preview.py
3. P1 — Grounding verification for unitless benchmark scores, benchmark binding, and unquoted commands
4. P1 — Operational failure classification (total/partial source outages, incomplete ranker verdicts, diagnostics, retry recovery)
"""

from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import Mock, patch

import pytest

import main
import preview
from src import digest_claim, fetcher
from src.fetcher import AllSourcesFailedError, fetch_all, get_last_fetch_health
from src.grounding import verify_summary_grounding
from src.news_ranker import _parse_verdict, get_last_ranking_outcome, rank_news_ranked
from src.news_summarizer import RELEASE_TYPES, SUMMARY_FIELDS
from src.telegram_sender import AmbiguousDeliveryError, PreDeliveryError


class _FakeAtomicRedis:
    """In-memory atomic Redis simulator supporting SET NX, GET, and Lua CAS ops."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.fail_cas_set = False
        self.fail_set_nx = False

    def set_if_absent(self, key: str, value, ttl_seconds=None) -> bool:
        if self.fail_set_nx:
            raise OSError("redis unreachable on SET NX")
        if key in self.store:
            return False
        self.store[key] = json.dumps(value)
        return True

    def get_raw(self, key: str) -> str | None:
        return self.store.get(key)

    def compare_and_set(self, key: str, expected_raw: str, value, ttl_seconds: int) -> bool:
        if self.fail_cas_set:
            raise OSError("redis write timeout during CAS")
        if self.store.get(key) != expected_raw:
            return False
        self.store[key] = json.dumps(value)
        return True

    def compare_and_delete(self, key: str, expected_raw: str) -> bool:
        if self.store.get(key) != expected_raw:
            return False
        del self.store[key]
        return True


def _patch_fake_redis(redis_sim: _FakeAtomicRedis):
    return (
        patch("src.digest_claim.kv_set_if_absent", side_effect=redis_sim.set_if_absent),
        patch("src.digest_claim.kv_get_raw", side_effect=redis_sim.get_raw),
        patch("src.digest_claim.kv_compare_and_set", side_effect=redis_sim.compare_and_set),
        patch("src.digest_claim.kv_compare_and_delete", side_effect=redis_sim.compare_and_delete),
    )


def _sample_item():
    return {
        "title": "vLLM v0.20.0 released",
        "raw_summary": "vLLM v0.20.0 improves throughput by 10% on H100 GPUs. Install with pip install vllm.",
        "summary": "vLLM v0.20.0 improves throughput by 10% on H100 GPUs. Install with pip install vllm.",
        "url": "https://github.com/vllm-project/vllm/releases/tag/v0.20.0",
        "source": "GitHub",
        "published": "2026-12-13T10:00:00Z",
        "type": "release",
    }


def _grounded_brief(**overrides):
    base = {
        "what_shipped": "vLLM v0.20.0 released for H100 serving.",
        "capabilities": "Improves throughput by 10% on H100 GPUs.",
        "availability": "Install via pip install vllm from https://github.com/vllm-project/vllm/releases/tag/v0.20.0.",
        "why_it_matters": "Directly increases serving throughput on H100 clusters.",
        "caveats": "Self-reported H100 benchmarks.",
        "release_type": "infrastructure",
    }
    base.update(overrides)
    return base


class TestP0AmbiguousDeliveryAndAtomicClaims:
    """End-to-end regressions for Blocker 1 (and Codex 4907110776)."""

    def test_ambiguous_timeout_plus_redis_write_failure_blocks_subsequent_delivery(
        self, env_vars, monkeypatch
    ):
        """Telegram accepts, response times out, mark_ambiguous_today fails to write ->
        claim stays locked in `sending`, release_today refuses to delete it, and the
        next workflow execution MUST NOT send a second Telegram message."""
        monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.com")
        monkeypatch.setenv("KV_REST_API_TOKEN", "tok")
        monkeypatch.setenv("REQUIRE_DURABLE_CLAIM", "true")
        monkeypatch.setenv("DIGEST_CLAIM_OWNER", "run-101")

        redis_sim = _FakeAtomicRedis()
        redis_sim.fail_cas_set = True  # Simulates Redis failing when mark_ambiguous_today writes!
        item = _sample_item()
        grounded = {**item, **_grounded_brief(), "grounding_passed": True}

        p1, p2, p3, p4 = _patch_fake_redis(redis_sim)
        with p1, p2, p3, p4, \
                patch("main.has_delivered_or_ambiguous_on_date", return_value=False), \
                patch("main.get_sent_top_paper_ids", return_value=set()), \
                patch("main.get_active_keywords", return_value=["vllm"]), \
                patch("main.fetch_all", return_value=[item]), \
                patch("main.rank_news_ranked", return_value=[item]), \
                patch("main.summarize_release", return_value=grounded), \
                patch("main.export_digest") as mock_exp, \
                patch("main.send_telegram_message", side_effect=AmbiguousDeliveryError("read timeout")) as mock_send:
            with pytest.raises(SystemExit) as exc:
                main.main()
            assert exc.value.code == 1
            assert mock_send.call_count == 1
            assert mock_exp.call_args.kwargs["delivery_status"] == "ambiguous_delivery"

            # Verify claim remained locked in `sending` despite CAS failure
            assert len(redis_sim.store) == 1
            stored = json.loads(next(iter(redis_sim.store.values())))
            assert stored["status"] == "sending"
            assert stored["owner"] == "run-101"

            # Even if Redis recovers and something tries release_today, `sending` MUST stay locked!
            redis_sim.fail_cas_set = False
            assert digest_claim.release_today(owner="run-101") is False
            assert digest_claim.can_send_today() is False

            # Subsequent workflow run (different run ID) sees locked claim and sends ZERO Telegram messages!
            monkeypatch.setenv("DIGEST_CLAIM_OWNER", "run-102")
            mock_send.reset_mock()
            mock_send.side_effect = None
            mock_send.return_value = True
            main.main()
            mock_send.assert_not_called()

    def test_pre_delivery_failure_releases_owned_claim_and_allows_retry_recovery(
        self, env_vars, monkeypatch
    ):
        """Proven PreDeliveryError transitions sending -> pre_delivery_failed and CAS-deletes,
        enabling the subsequent tick to deliver once."""
        monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.com")
        monkeypatch.setenv("KV_REST_API_TOKEN", "tok")
        monkeypatch.setenv("REQUIRE_DURABLE_CLAIM", "true")
        monkeypatch.setenv("DIGEST_CLAIM_OWNER", "run-201")

        redis_sim = _FakeAtomicRedis()
        item = _sample_item()
        grounded = {**item, **_grounded_brief(), "grounding_passed": True}

        p1, p2, p3, p4 = _patch_fake_redis(redis_sim)
        with p1, p2, p3, p4, \
                patch("main.has_delivered_or_ambiguous_on_date", return_value=False), \
                patch("main.get_sent_top_paper_ids", return_value=set()), \
                patch("main.get_active_keywords", return_value=["vllm"]), \
                patch("main.fetch_all", return_value=[item]), \
                patch("main.rank_news_ranked", return_value=[item]), \
                patch("main.summarize_release", return_value=grounded), \
                patch("main.export_digest"), \
                patch("main.send_telegram_message", side_effect=PreDeliveryError("HTTP 400")) as mock_send:
            with pytest.raises(SystemExit) as exc:
                main.main()
            assert exc.value.code == 1
            assert redis_sim.store == {}  # Positively established non-delivery released claim

            # Next tick retries and succeeds cleanly
            monkeypatch.setenv("DIGEST_CLAIM_OWNER", "run-202")
            mock_send.side_effect = None
            mock_send.return_value = True
            main.main()
            assert mock_send.call_count == 2
            stored = json.loads(next(iter(redis_sim.store.values())))
            assert stored["status"] == "delivered"
            assert stored["owner"] == "run-202"

    def test_ownership_prevents_other_runner_from_mutating_or_releasing_claim(self, monkeypatch):
        monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.com")
        monkeypatch.setenv("KV_REST_API_TOKEN", "tok")
        redis_sim = _FakeAtomicRedis()

        p1, p2, p3, p4 = _patch_fake_redis(redis_sim)
        with p1, p2, p3, p4:
            ok, _ = digest_claim.acquire_sending_claim(owner="runner-A")
            assert ok is True
            assert digest_claim.mark_delivered_today("p1", owner="runner-B") is False
            assert digest_claim.release_pre_delivery_claim("err", owner="runner-B") is False
            assert digest_claim.mark_delivered_today("p1", owner="runner-A") is True


class TestP0MaxOneTopicPerDayAndForceConstraints:
    """Regressions for Blocker 2: constrained force, fail-closed claim acquisition, preview.py."""

    def test_force_cannot_resend_after_delivered_or_ambiguous(self, monkeypatch):
        monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.com")
        monkeypatch.setenv("KV_REST_API_TOKEN", "tok")
        redis_sim = _FakeAtomicRedis()

        p1, p2, p3, p4 = _patch_fake_redis(redis_sim)
        with p1, p2, p3, p4:
            ok, _ = digest_claim.acquire_sending_claim(owner="run-1")
            assert ok is True
            assert digest_claim.mark_delivered_today("p1", owner="run-1") is True
            assert digest_claim.claim_today(force=True, owner="run-2") is False
            assert digest_claim.can_send_today() is False

    def test_claim_acquisition_failure_never_calls_telegram(self, env_vars, monkeypatch):
        monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.com")
        monkeypatch.setenv("KV_REST_API_TOKEN", "tok")
        monkeypatch.setenv("REQUIRE_DURABLE_CLAIM", "true")

        redis_sim = _FakeAtomicRedis()
        redis_sim.fail_set_nx = True
        item = _sample_item()
        grounded = {**item, **_grounded_brief(), "grounding_passed": True}

        p1, p2, p3, p4 = _patch_fake_redis(redis_sim)
        with p1, p2, p3, p4, \
                patch("main.has_delivered_or_ambiguous_on_date", return_value=False), \
                patch("main.get_sent_top_paper_ids", return_value=set()), \
                patch("main.get_active_keywords", return_value=["vllm"]), \
                patch("main.fetch_all", return_value=[item]), \
                patch("main.rank_news_ranked", return_value=[item]), \
                patch("main.summarize_release", return_value=grounded), \
                patch("main.export_digest") as mock_exp, \
                patch("main.send_telegram_message") as mock_send:
            with pytest.raises(SystemExit) as exc:
                main.main()
            assert exc.value.code == 1
            mock_send.assert_not_called()
            assert "claim_acquisition_failed" in mock_exp.call_args.kwargs["failure_reason"]

    def test_github_actions_missing_kv_credentials_refuses_delivery(self, env_vars, monkeypatch):
        """In GitHub Actions (GITHUB_ACTIONS=true), missing KV credentials must fail closed."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.delenv("KV_REST_API_URL", raising=False)
        monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
        item = _sample_item()
        grounded = {**item, **_grounded_brief(), "grounding_passed": True}

        with patch("main.has_delivered_or_ambiguous_on_date", return_value=False), \
                patch("main.get_sent_top_paper_ids", return_value=set()), \
                patch("main.get_active_keywords", return_value=["vllm"]), \
                patch("main.fetch_all", return_value=[item]), \
                patch("main.rank_news_ranked", return_value=[item]), \
                patch("main.summarize_release", return_value=grounded), \
                patch("main.export_digest") as mock_exp, \
                patch("main.send_telegram_message") as mock_send:
            with pytest.raises(SystemExit) as exc:
                main.main()
            assert exc.value.code == 1
            mock_send.assert_not_called()
            assert "claim_acquisition_failed" in mock_exp.call_args.kwargs["failure_reason"]

    def test_direct_execution_refuses_resend_when_today_already_delivered_in_digests(
        self, env_vars, monkeypatch
    ):
        monkeypatch.delenv("KV_REST_API_URL", raising=False)
        monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.delenv("REQUIRE_DURABLE_CLAIM", raising=False)

        with patch("main.has_delivered_or_ambiguous_on_date", return_value=True), \
                patch("main.fetch_all") as mock_fetch, \
                patch("main.send_telegram_message") as mock_send:
            with pytest.raises(SystemExit) as exc:
                main.main()
            assert exc.value.code == 0
            mock_fetch.assert_not_called()
            mock_send.assert_not_called()

    def test_preview_fails_closed_and_never_sends_telegram(self, env_vars, capsys):
        item = _sample_item()
        with patch("preview.get_active_keywords", return_value=["vllm"]), \
                patch("preview.fetch_all", return_value=[item]), \
                patch("preview.attach_article_text", return_value=[item]), \
                patch("preview.rank_news_ranked", return_value=[]), \
                patch("preview.get_last_ranking_outcome", return_value=("abstained", "rejected")):
            with pytest.raises(SystemExit) as exc:
                preview.main()
            assert exc.value.code == 0
            payload = json.loads(capsys.readouterr().out)
            assert payload["abstained"] is True


class TestP1GroundingBenchmarksAndUnquotedCommands:
    """Regressions for Blocker 3 (and Codex 4907110782)."""

    def test_rejects_fabricated_unitless_mmlu_score(self):
        item = {
            "title": "Model X evaluation report",
            "raw_summary": "The model scores 72.5 on MMLU in our evaluation.",
            "url": "https://lab.example/model-x",
            "source": "Lab",
        }
        ok, violations = verify_summary_grounding(
            _grounded_brief(
                what_shipped="Model X evaluation report published.",
                capabilities="The model scores 92.5 on MMLU in our evaluation.",
                availability="See https://lab.example/model-x for details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("benchmark_score" in v or "score_value" in v for v in violations)

    def test_accepts_grounded_unitless_mmlu_score(self):
        item = {
            "title": "Model X evaluation report",
            "raw_summary": "The model scores 72.5 on MMLU in our evaluation.",
            "url": "https://lab.example/model-x",
            "source": "Lab",
        }
        ok, violations = verify_summary_grounding(
            _grounded_brief(
                what_shipped="Model X evaluation report published.",
                capabilities="The model scores 72.5 on MMLU in our evaluation.",
                availability="See https://lab.example/model-x for details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is True
        assert violations == []

    def test_rejects_cross_benchmark_score_swap(self):
        """Source 'MMLU 72.5. GPQA 92.5.' must NOT verify 'MMLU 92.5'."""
        item = {
            "title": "Model X benchmarks",
            "raw_summary": "Model X achieved MMLU 72.5. On GPQA it reached 92.5.",
            "url": "https://lab.example/bench",
            "source": "Lab",
        }
        ok, violations = verify_summary_grounding(
            _grounded_brief(
                what_shipped="Model X benchmarks released.",
                capabilities="Model X achieved MMLU 92.5 in evaluation.",
                availability="See https://lab.example/bench for details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("mmlu:92.5" in v for v in violations)

    def test_rejects_unsupported_unquoted_python_and_cli_commands(self):
        for cmd in (
            "Run python invented_script.py to benchmark locally.",
            "Run python3 -m fabricated.runner to test.",
            "Run bash install_all.sh to set up.",
            "Run ./run_eval.sh on your cluster.",
            "Run docker run --gpus all evil/image to serve.",
        ):
            ok, violations = verify_summary_grounding(
                _grounded_brief(availability=cmd),
                _sample_item(),
                required_fields=SUMMARY_FIELDS,
                enum_constraints={"release_type": RELEASE_TYPES},
            )
            assert ok is False, f"Expected rejection for unquoted command: {cmd}"
            assert any("fabricated_command" in v for v in violations)

    def test_prose_mentioning_python_version_is_not_flagged_as_command(self):
        item = {
            "title": "SDK release for Python 3.11",
            "raw_summary": "This SDK supports Python 3.11 and improves batching stability across Linux runners.",
            "url": "https://lab.example/sdk",
            "source": "Lab",
        }
        ok, violations = verify_summary_grounding(
            _grounded_brief(
                what_shipped="SDK release supporting Python 3.11.",
                capabilities="Improves batching stability across Linux runners.",
                availability="See https://lab.example/sdk for Python 3.11 details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is True
        assert violations == []


class TestP1OperationalFailureClassification:
    """Regressions for Blocker 4: total/partial outages, incomplete verdicts, diagnostics."""

    def test_all_seven_collectors_failing_raises_all_sources_failed_error(self):
        with patch("src.fetcher.fetch_blog_posts", side_effect=OSError("dns")), \
                patch("src.fetcher.fetch_github_releases", side_effect=OSError("dns")), \
                patch("src.fetcher.fetch_hackernews_stories", side_effect=OSError("dns")), \
                patch("src.fetcher.fetch_huggingface_papers", side_effect=OSError("dns")), \
                patch("src.fetcher.fetch_openai_changelog", side_effect=OSError("dns")), \
                patch("src.fetcher.fetch_anthropic_posts", side_effect=OSError("dns")), \
                patch("src.fetcher.fetch_anthropic_release_notes", side_effect=OSError("dns")):
            with pytest.raises(AllSourcesFailedError) as exc:
                fetch_all(filter_keywords=["vllm"])
            assert exc.value.health["all_failed"] is True
            assert len(exc.value.health["failed_sources"]) == 7

    def test_partial_outage_proceeds_with_healthy_items_and_records_health(self):
        fresh = {**_sample_item(), "published": "2099-01-01T00:00:00+00:00"}
        with patch("src.fetcher.fetch_blog_posts", side_effect=OSError("blog down")), \
                patch("src.fetcher.fetch_github_releases", return_value=[fresh]), \
                patch("src.fetcher.fetch_hackernews_stories", return_value=[]), \
                patch("src.fetcher.fetch_huggingface_papers", return_value=[]), \
                patch("src.fetcher.fetch_openai_changelog", return_value=[]), \
                patch("src.fetcher.fetch_anthropic_posts", return_value=[]), \
                patch("src.fetcher.fetch_anthropic_release_notes", return_value=[]):
            results = fetch_all(filter_keywords=["vllm"])
        assert len(results) == 1
        health = get_last_fetch_health()
        assert health["partial_outage"] is True
        assert "Blogs" in health["failed_sources"]
        assert "GitHub" in health["succeeded_sources"]

    def test_legitimate_quiet_day_all_sources_healthy_empty_does_not_raise(self):
        with patch("src.fetcher.fetch_blog_posts", return_value=[]), \
                patch("src.fetcher.fetch_github_releases", return_value=[]), \
                patch("src.fetcher.fetch_hackernews_stories", return_value=[]), \
                patch("src.fetcher.fetch_huggingface_papers", return_value=[]), \
                patch("src.fetcher.fetch_openai_changelog", return_value=[]), \
                patch("src.fetcher.fetch_anthropic_posts", return_value=[]), \
                patch("src.fetcher.fetch_anthropic_release_notes", return_value=[]):
            results = fetch_all(filter_keywords=["vllm"])
        assert results == []
        health = get_last_fetch_health()
        assert health["all_failed"] is False
        assert health["failed_sources"] == {}

    def test_incomplete_ranker_verdict_is_operational_error_not_abstention(self):
        """Empty keep with unjudged candidates and no explicit abstain=true must return None."""
        assert _parse_verdict('{"keep": [], "reject": []}', 3) is None
        assert _parse_verdict('{"keep": [], "reject": [{"index": 1, "why": "ad"}]}', 3) is None
        # Complete rejection of all 3 items IS valid abstention
        res = _parse_verdict(
            '{"keep": [], "reject": [{"index": 1, "why": "a"}, {"index": 2, "why": "b"}, {"index": 3, "why": "c"}]}',
            3,
        )
        assert res is not None and res[0] == []
        # Explicit abstain=true with non-empty reason IS valid abstention
        res_explicit = _parse_verdict(
            '{"keep": [], "reject": [], "abstain": true, "reason": "No item met quality bar"}',
            3,
        )
        assert res_explicit is not None and res_explicit[0] == []

    def test_total_outage_writes_step_summary_diagnostics_and_exits_nonzero(
        self, env_vars, monkeypatch, tmp_path
    ):
        summary_file = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
        outage = AllSourcesFailedError({
            "total_sources": 7,
            "succeeded_sources": [],
            "failed_sources": {"Blogs": "timeout", "GitHub": "timeout"},
            "all_failed": True,
            "partial_outage": False,
            "items_raw": 0,
        })
        with patch("main.has_delivered_or_ambiguous_on_date", return_value=False), \
                patch("main.get_active_keywords", return_value=["vllm"]), \
                patch("main.fetch_all", side_effect=outage), \
                patch("main.export_digest") as mock_exp, \
                patch("main.send_telegram_message") as mock_send:
            with pytest.raises(SystemExit) as exc:
                main.main()
        assert exc.value.code == 1
        mock_send.assert_not_called()
        assert mock_exp.call_args.kwargs["delivery_status"] == "failed"
        diag_text = summary_file.read_text(encoding="utf-8")
        assert "AllSourcesFailedError" in diag_text
        assert "Blogs" in diag_text
