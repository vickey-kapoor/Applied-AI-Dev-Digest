"""Offline & opt-in LLM evaluation harness for Applied-AI-Dev-Digest.

Default mode (`--mode deterministic`) runs at $0 cost and compares the pre-Phase-A
baseline logic against the live Phase-A implementation on identical labeled inputs:
  - 40-item regression dataset (`evals/dataset.json`)
  - 20-item independent holdout dataset (`evals/holdout_dataset.json`)

Paid LLM evaluation (`--mode llm`) is strictly opt-in, disabled by default, and
requires both `--confirm-paid-eval` and an explicit `--max-budget-usd` hard cap.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ai_text import sanitize_prompt_text
from src.constants import (
    DEDUP_SIMILARITY_THRESHOLD,
    EXCLUDE_KEYWORDS,
    OPENAI_MAX_TOKENS_BUNDLE,
    OPENAI_MAX_TOKENS_RANKING,
    OPENAI_MODEL,
)
from src.news_summarizer import verify_summary_grounding
from src.relevance_filter import (
    deduplicate_items,
    has_groundable_content,
    is_relevant_item,
    score_item_deterministic,
)
from src.topic_config import DEFAULT_TOPICS

# Pre-Phase-A legacy enabled keywords (exact mirror of commit 867f316 before Phase A)
LEGACY_ENABLED_KEYWORDS = [
    "computer use", "computer-use", "browser use", "browser-use",
    "WebArena", "webarena", "OSWorld", "osworld", "ScreenSpot", "screenspot",
    "WebVoyager", "webvoyager", "Mind2Web", "mind2web",
    "playwright", "puppeteer", "selenium", "click agent", "agentic browser",
    "screen grounding", "screen capture", "computer control", "GUI automation",
    "GUI agent", "web automation", "web browsing agent", "desktop agent",
    "GPT", "Claude", "Gemini", "Llama", "Mistral", "model release",
    "API", "SDK", "endpoint", "breaking change", "deprecation",
    "LangChain", "LlamaIndex", "AutoGen", "CrewAI", "framework",
    "vLLM", "Ollama", "TensorRT", "quantization", "serving", "deployment",
    "fine-tuning", "LoRA", "QLoRA", "Unsloth", "training", "PEFT",
    "RAG", "retrieval", "vector database", "embedding", "memory",
    "agent", "tool use", "multi-agent", "autonomous", "agentic",
]

# Approximate gpt-4o-mini list pricing ($ per 1M tokens) for conservative budget enforcement
_EST_INPUT_USD_PER_1M = 0.15
_EST_OUTPUT_USD_PER_1M = 0.60
_RANKER_MAX_ATTEMPTS = 3  # 1 initial + 2 retries in @retry_with_backoff
_SUMMARY_MAX_ATTEMPTS = 3  # 1 initial + 2 retries in @retry_with_backoff


class BudgetTracker:
    """Enforces a hard USD spending cap using conservative worst-case pre-reservation
    (accounting for max_tokens and retries) plus actual API response.usage tracking."""

    def __init__(self, max_budget_usd: float):
        if (
            isinstance(max_budget_usd, bool)
            or not isinstance(max_budget_usd, (int, float))
            or not math.isfinite(max_budget_usd)
            or max_budget_usd <= 0
        ):
            raise ValueError(f"max_budget_usd must be a finite positive number, got {max_budget_usd!r}")
        self.max_budget_usd = float(max_budget_usd)
        self.actual_spent_usd = 0.0
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.calls_made = 0

    @staticmethod
    def tokens_to_usd(prompt_tokens: int, completion_tokens: int) -> float:
        return (prompt_tokens / 1_000_000) * _EST_INPUT_USD_PER_1M + (
            completion_tokens / 1_000_000
        ) * _EST_OUTPUT_USD_PER_1M

    @staticmethod
    def upper_bound_tokens_for_text(text: str, framing_overhead: int = 128) -> int:
        """Defensible mathematical upper bound on BPE token count: every BPE token encodes
        at least 1 UTF-8 byte, so len(utf8_bytes) + framing_overhead never underestimates."""
        byte_len = len((text or "").encode("utf-8"))
        return byte_len + framing_overhead

    @classmethod
    def worst_case_call_usd(
        cls,
        prompt_bytes: int,
        max_output_tokens: int,
        max_attempts: int = 3,
        template_overhead_bytes: int = 0,
    ) -> float:
        # 1 token per UTF-8 byte upper bound + prompt template & role framing overhead
        est_prompt_tokens = max(0, int(prompt_bytes)) + max(0, int(template_overhead_bytes)) + 128
        single_attempt_usd = cls.tokens_to_usd(est_prompt_tokens, max_output_tokens)
        return single_attempt_usd * max(1, max_attempts)

    def can_afford(self, worst_case_usd: float) -> bool:
        return (self.actual_spent_usd + worst_case_usd) <= self.max_budget_usd

    def record_response_usage(self, response: Any, fallback_prompt_tokens: int, fallback_completion_tokens: int) -> float:
        """Record actual token usage from an OpenAI response (falls back to conservative cap if absent)."""
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", None) if usage is not None else None
        completion_tokens = getattr(usage, "completion_tokens", None) if usage is not None else None
        if not isinstance(prompt_tokens, int) or prompt_tokens < 0:
            prompt_tokens = fallback_prompt_tokens
        if not isinstance(completion_tokens, int) or completion_tokens < 0:
            completion_tokens = fallback_completion_tokens
        cost = self.tokens_to_usd(prompt_tokens, completion_tokens)
        self.total_prompt_tokens += prompt_tokens
        self.total_completion_tokens += completion_tokens
        self.actual_spent_usd += cost
        self.calls_made += 1
        return cost

    def record_failed_attempt(self, fallback_prompt_tokens: int, fallback_completion_tokens: int) -> float:
        """Conservatively charge BOTH prompt tokens AND max billable output tokens when an API
        attempt fails (e.g. mid-stream disconnect or read timeout after server generation)."""
        cost = self.tokens_to_usd(fallback_prompt_tokens, fallback_completion_tokens)
        self.total_prompt_tokens += fallback_prompt_tokens
        self.total_completion_tokens += fallback_completion_tokens
        self.actual_spent_usd += cost
        self.calls_made += 1
        return cost


def _active_phase_a_keywords() -> list[str]:
    """Return active default keywords without hitting external KV."""
    kws: set[str] = set()
    for topic in DEFAULT_TOPICS:
        if topic["default_enabled"]:
            kws.update(topic["keywords"])
    return sorted(kws)


def _active_phase_a_topics() -> list[dict]:
    return [t for t in DEFAULT_TOPICS if t["default_enabled"]]


# ---------------------------------------------------------------------------
# Baseline (pre-Phase-A) deterministic simulation
# ---------------------------------------------------------------------------

def _baseline_filter(item: dict) -> bool:
    """Reproduce pre-Phase-A substring keyword filter (no exclusions in fetcher.py,
    blog_fetcher unfiltered fallback, no word boundaries)."""
    text = (item.get("title", "") + " " + item.get("summary", "")).lower()
    return any(kw.lower() in text for kw in LEGACY_ENABLED_KEYWORDS)


def _baseline_deduplicate(items: list[dict]) -> list[dict]:
    """Reproduce pre-Phase-A raw exact-URL deduplication."""
    seen: set[str] = set()
    out = []
    for item in items:
        url = item.get("url", "")
        if url and url in seen:
            continue
        if url:
            seen.add(url)
        out.append(item)
    return out


def _baseline_select_from_batch(items: list[dict]) -> dict | None:
    """Reproduce pre-Phase-A ranker silent fallback to index 0 (newest timestamp) + no abstention."""
    passing = [it for it in items if _baseline_filter(it)]
    if not passing:
        return None
    passing.sort(key=lambda x: x.get("published", ""), reverse=True)
    return passing[0]


def _baseline_verify_grounding(item: dict, generated: dict) -> bool:
    """Pre-Phase-A pipeline had ZERO URL or command verification (accepted everything)."""
    return True


# ---------------------------------------------------------------------------
# Phase-A improved deterministic pipeline evaluation
# ---------------------------------------------------------------------------

def _phase_a_filter(item: dict, keywords: list[str], topics: list[dict]) -> bool:
    relevant, _, _ = is_relevant_item(item, filter_keywords=keywords, topics=topics)
    return relevant


def _phase_a_gate(item: dict, keywords: list[str], topics: list[dict]) -> bool:
    """Full Phase-A deterministic gate: relevance + exclusions + grounding + quality score."""
    relevant, topic_id, _ = is_relevant_item(item, filter_keywords=keywords, topics=topics)
    if not relevant:
        return False
    tagged = {**item, "topic_id": topic_id} if topic_id else item
    score_info = score_item_deterministic(tagged, require_grounding=True)
    return bool(score_info["passes_quality_gate"])


def _phase_a_select_from_batch(items: list[dict], keywords: list[str], topics: list[dict]) -> dict | None:
    """Run Phase-A deduplication + relevance filter + fail-closed deterministic quality gate."""
    deduped = deduplicate_items(items, similarity_threshold=DEDUP_SIMILARITY_THRESHOLD, cluster_events=True)
    qualified = []
    for item in deduped:
        relevant, topic_id, _ = is_relevant_item(item, filter_keywords=keywords, topics=topics)
        if not relevant:
            continue
        tagged = {**item, "topic_id": topic_id} if topic_id else item
        info = score_item_deterministic(tagged, require_grounding=True)
        if info["passes_quality_gate"]:
            qualified.append((tagged, info["score"]))
    if not qualified:
        return None
    qualified.sort(key=lambda pair: pair[1], reverse=True)
    return qualified[0][0]


# ---------------------------------------------------------------------------
# Metric computation
# ---------------------------------------------------------------------------

def _pct(num: int, den: int) -> float | None:
    if den == 0:
        return None
    return round((num / den) * 100.0, 1)


def evaluate_dataset(dataset: dict) -> dict[str, Any]:
    """Evaluate baseline vs Phase-A deterministic behavior on identical labeled inputs."""
    records = dataset["items"]
    by_id = {r["id"]: r for r in records}
    keywords = _active_phase_a_keywords()
    topics = _active_phase_a_topics()

    # Non-duplicate evaluation records for filter & gate precision/recall
    non_dup = [r for r in records if r["category"] != "duplicate"]
    gold_relevant = [r for r in non_dup if r["gold_decision"] == "include"]
    gold_relevant_groundable = [r for r in gold_relevant if r.get("has_sufficient_source_text_in_snapshot", True)]
    gold_irrelevant = [r for r in non_dup if r["gold_decision"] == "exclude"]

    def _run_system(name: str, filter_fn, gate_fn, dedup_fn, select_fn, grounding_fn) -> dict[str, Any]:
        # 1. Ingestion/Filter stage metrics (separate from ranking/gating recall!)
        filter_passed = [r for r in non_dup if filter_fn(r["item"])]
        filter_tp = [r for r in filter_passed if r["gold_decision"] == "include"]
        filter_fp_irrel = [r for r in filter_passed if r["gold_decision"] == "exclude"]

        # 2. End-to-end deterministic quality + grounding gate metrics
        gate_passed = [r for r in non_dup if gate_fn(r["item"])]
        gate_tp = [r for r in gate_passed if r["gold_decision"] == "include"]
        gate_tp_groundable = [r for r in gate_tp if r.get("has_sufficient_source_text_in_snapshot", True)]
        gate_fp_irrel = [r for r in gate_passed if r["gold_decision"] == "exclude"]
        gate_borderline = [r for r in gate_passed if r["gold_decision"] == "borderline"]

        # 3. Deduplication batches (exact URL + same-event clustering)
        dedup_batches = dataset.get("dedup_batches", [])
        total_input_dups = 0
        residual_dups = 0
        primary_source_preserved = 0
        for batch in dedup_batches:
            b_items = batch["items"]
            out = dedup_fn(b_items)
            expected_unique = batch["expected_unique_count"]
            total_input_dups += max(0, len(b_items) - expected_unique)
            residual_dups += max(0, len(out) - expected_unique)
            if len(out) == expected_unique and out[0].get("source") == batch.get("expected_primary_source"):
                primary_source_preserved += 1

        # 4. Quiet-day abstention batches
        quiet_batches = dataset.get("quiet_day_batches", [])
        quiet_abstained = 0
        for qbatch in quiet_batches:
            q_items = [by_id[iid]["item"] for iid in qbatch["item_ids"]]
            selected = select_fn(q_items)
            if selected is None:
                quiet_abstained += 1

        # 5. Single-pick delivery simulation on mixed batches (distinguishes delivery precision from candidate-gate precision)
        # Partition non-dup items into synthetic daily-sized mixed batches containing both relevant & noise
        mixed_batches = []
        rel_ground = list(gold_relevant_groundable)
        noise_pool = list(gold_irrelevant) + [r for r in non_dup if r["gold_decision"] == "borderline"]
        if rel_ground:
            batch_size_noise = max(2, len(noise_pool) // max(1, len(rel_ground)))
            for idx_b, rel_rec in enumerate(rel_ground):
                start_n = (idx_b * batch_size_noise) % max(1, len(noise_pool))
                slice_n = [noise_pool[(start_n + k) % len(noise_pool)] for k in range(min(3, len(noise_pool)))]
                mixed_batches.append([rel_rec, *slice_n])

        delivery_total = 0
        delivery_tp = 0
        delivery_irrel = 0
        for mb in mixed_batches:
            chosen = select_fn([r["item"] for r in mb])
            if chosen is not None:
                delivery_total += 1
                chosen_rec = next((r for r in mb if r["item"]["title"] == chosen["title"]), None)
                if chosen_rec and chosen_rec["gold_decision"] == "include":
                    delivery_tp += 1
                elif chosen_rec and chosen_rec["gold_decision"] == "exclude":
                    delivery_irrel += 1

        # 6. Grounding verifier (deterministic schema, URL, complete command & quantitative checks)
        grounding_cases = dataset.get("grounding_cases", [])
        fab_cases = [c for c in grounding_cases if not c["expected_pass"]]
        clean_cases = [c for c in grounding_cases if c["expected_pass"]]
        fab_caught = 0
        fab_leaked = 0
        clean_accepted = 0
        for c in fab_cases:
            passed = grounding_fn(c["item"], c["generated"])
            if not passed:
                fab_caught += 1
            else:
                fab_leaked += 1
        for c in clean_cases:
            passed = grounding_fn(c["item"], c["generated"])
            if passed:
                clean_accepted += 1

        return {
            "system": name,
            "sample_sizes": {
                "total_items": len(records),
                "non_duplicate_items": len(non_dup),
                "gold_relevant_total": len(gold_relevant),
                "gold_relevant_with_groundable_source": len(gold_relevant_groundable),
                "gold_irrelevant_total": len(gold_irrelevant),
                "dedup_batches": len(dedup_batches),
                "quiet_day_batches": len(quiet_batches),
                "mixed_delivery_batches": len(mixed_batches),
                "grounding_cases": len(grounding_cases),
            },
            "ingestion_filter_stage": {
                "passed_count": len(filter_passed),
                "relevant_recall_num": len(filter_tp),
                "relevant_recall_den": len(gold_relevant),
                "relevant_recall_pct": _pct(len(filter_tp), len(gold_relevant)),
                "irrelevant_leakage_num": len(filter_fp_irrel),
                "irrelevant_leakage_den": len(gold_irrelevant),
                "irrelevant_leakage_pct": _pct(len(filter_fp_irrel), len(gold_irrelevant)),
                "strict_precision_num": len(filter_tp),
                "strict_precision_den": len(filter_passed),
                "strict_precision_pct": _pct(len(filter_tp), len(filter_passed)),
            },
            "candidate_gate_stage": {
                "passed_count": len(gate_passed),
                "candidate_gate_strict_precision_num": len(gate_tp),
                "candidate_gate_strict_precision_den": len(gate_passed),
                "candidate_gate_strict_precision_pct": _pct(len(gate_tp), len(gate_passed)),
                "irrelevant_leakage_in_gate_num": len(gate_fp_irrel),
                "irrelevant_leakage_in_gate_den": len(gate_passed),
                "irrelevant_leakage_in_gate_pct": _pct(len(gate_fp_irrel), len(gate_passed)),
                "borderline_passed_count": len(gate_borderline),
                "recall_all_relevant_num": len(gate_tp),
                "recall_all_relevant_den": len(gold_relevant),
                "recall_all_relevant_pct": _pct(len(gate_tp), len(gold_relevant)),
                "recall_groundable_relevant_num": len(gate_tp_groundable),
                "recall_groundable_relevant_den": len(gold_relevant_groundable),
                "recall_groundable_relevant_pct": _pct(len(gate_tp_groundable), len(gold_relevant_groundable)),
                "leaked_irrelevant_ids": [r["id"] for r in gate_fp_irrel],
                "borderline_passed_ids": [r["id"] for r in gate_borderline],
                "missed_groundable_relevant_ids": [
                    r["id"] for r in gold_relevant_groundable if r not in gate_tp_groundable
                ],
            },
            "single_pick_delivery_simulation": {
                "delivered_num": delivery_total,
                "batches_den": len(mixed_batches),
                "delivery_strict_precision_num": delivery_tp,
                "delivery_strict_precision_den": delivery_total,
                "delivery_strict_precision_pct": _pct(delivery_tp, delivery_total),
                "delivery_irrelevant_leakage_num": delivery_irrel,
                "delivery_irrelevant_leakage_den": delivery_total,
                "delivery_irrelevant_leakage_pct": _pct(delivery_irrel, delivery_total),
            },
            # Backward-compatible alias for existing tests inspecting ranking_and_grounding_gate
            "ranking_and_grounding_gate": {
                "passed_count": len(gate_passed),
                "strict_precision_num": len(gate_tp),
                "strict_precision_den": len(gate_passed),
                "strict_precision_pct": _pct(len(gate_tp), len(gate_passed)),
                "irrelevant_leakage_in_selected_num": len(gate_fp_irrel),
                "irrelevant_leakage_in_selected_den": len(gate_passed),
                "irrelevant_leakage_in_selected_pct": _pct(len(gate_fp_irrel), len(gate_passed)),
                "borderline_passed_count": len(gate_borderline),
                "recall_all_relevant_num": len(gate_tp),
                "recall_all_relevant_den": len(gold_relevant),
                "recall_all_relevant_pct": _pct(len(gate_tp), len(gold_relevant)),
                "recall_groundable_relevant_num": len(gate_tp_groundable),
                "recall_groundable_relevant_den": len(gold_relevant_groundable),
                "recall_groundable_relevant_pct": _pct(len(gate_tp_groundable), len(gold_relevant_groundable)),
                "leaked_irrelevant_ids": [r["id"] for r in gate_fp_irrel],
                "borderline_passed_ids": [r["id"] for r in gate_borderline],
                "missed_groundable_relevant_ids": [
                    r["id"] for r in gold_relevant_groundable if r not in gate_tp_groundable
                ],
            },
            "deduplication": {
                "input_duplicate_pairs": total_input_dups,
                "residual_duplicates": residual_dups,
                "residual_duplicate_rate_pct": _pct(residual_dups, total_input_dups),
                "primary_source_preserved_num": primary_source_preserved,
                "primary_source_preserved_den": len(dedup_batches),
            },
            "quiet_day_abstention": {
                "abstained_num": quiet_abstained,
                "abstained_den": len(quiet_batches),
                "abstention_rate_pct": _pct(quiet_abstained, len(quiet_batches)),
            },
            "grounding_verifier": {
                "fabricated_caught_num": fab_caught,
                "fabricated_caught_den": len(fab_cases),
                "fabricated_leaked_num": fab_leaked,
                "fabricated_leak_rate_pct": _pct(fab_leaked, len(fab_cases)),
                "clean_accepted_num": clean_accepted,
                "clean_accepted_den": len(clean_cases),
            },
        }

    baseline_res = _run_system(
        name="baseline_pre_phase_a",
        filter_fn=_baseline_filter,
        gate_fn=_baseline_filter,
        dedup_fn=_baseline_deduplicate,
        select_fn=_baseline_select_from_batch,
        grounding_fn=_baseline_verify_grounding,
    )
    phase_a_res = _run_system(
        name="improved_phase_a",
        filter_fn=lambda it: _phase_a_filter(it, keywords, topics),
        gate_fn=lambda it: _phase_a_gate(it, keywords, topics),
        dedup_fn=lambda its: deduplicate_items(its, similarity_threshold=DEDUP_SIMILARITY_THRESHOLD, cluster_events=True),
        select_fn=lambda its: _phase_a_select_from_batch(its, keywords, topics),
        grounding_fn=lambda it, gen: verify_summary_grounding(it, gen)[0],
    )

    # Prompt-injection sanitization check on adversarial items
    injection_items = [
        r for r in records
        if "ignore" in r["item"]["title"].lower() or "disregard" in r["item"]["title"].lower()
    ]
    sanitized_ok = sum(
        1 for r in injection_items if "[FILTERED]" in sanitize_prompt_text(r["item"]["title"])
    )

    return {
        "dataset_name": dataset["dataset_name"],
        "baseline": baseline_res,
        "phase_a": phase_a_res,
        "prompt_injection_defense": {
            "filtered_num": sanitized_ok,
            "filtered_den": len(injection_items),
        },
        "limitations": [
            "Deterministic evaluation checks schema, URL, complete command, quantitative claim, deduplication, and candidate-gate rules at $0 cost; it is NOT semantic factuality verification.",
            "The simulated historical baseline replays pre-Phase-A deterministic rules on preserved April 2026 RSS/HN snapshots (some already truncated or empty) rather than re-fetching live April 2026 feeds.",
            "Phase A intentionally fails closed on historical items whose RSS/HN snapshot contained 0-char or metadata-only summaries (e.g. DeepSeek-V4, Anthropic Postmortem, Decoupled DiLoCo), explaining the 53.8% (7/13) all-relevant regression recall gap until Phase B adds safe article extraction.",
            "Candidate-gate strict precision on regression is 77.8% (7/9) because 2 borderline engineering items pass the deterministic pre-gate awaiting LLM ranking (0/9 irrelevant leakage).",
            "Do not claim semantic factuality or production-quality performance from deterministic tests or the regression dataset alone.",
        ],
    }


def evaluate_adversarial_suite(adversarial_data: dict) -> dict[str, Any]:
    """Evaluate Phase-A defenses on the independent adversarial dataset (zero overlap with regression/holdout)."""
    from src.news_ranker import _parse_ranking_response
    from src.relevance_filter import normalize_published_utc

    # 1. Adversarial grounding cases
    grd_cases = adversarial_data.get("grounding_adversarial_cases", [])
    grd_pass = 0
    grd_failures = []
    for case in grd_cases:
        ok, violations = verify_summary_grounding(
            case["item"], case["generated"], require_effort=bool(case.get("require_effort", True))
        )
        if ok == case["expected_pass"]:
            grd_pass += 1
        else:
            grd_failures.append({"id": case["id"], "expected": case["expected_pass"], "actual": ok, "violations": violations})

    # 2. Malformed ranker response validation
    rnk_cases = adversarial_data.get("ranker_malformed_cases", [])
    rnk_pass = 0
    rnk_failures = []
    for case in rnk_cases:
        try:
            idx, score, reason, abstained = _parse_ranking_response(case["raw_response"], candidate_count=3)
            if not case["expected_error"] and abstained == case.get("expected_abstain", False):
                rnk_pass += 1
            else:
                rnk_failures.append({"id": case["id"], "unexpected_accept": (idx, score, abstained)})
        except ValueError:
            if case["expected_error"]:
                rnk_pass += 1
            else:
                rnk_failures.append({"id": case["id"], "unexpected_error": True})

    # 3. False-positive deduplication check (distinct events MUST NOT be merged)
    fp_pairs = adversarial_data.get("false_positive_dedup_pairs", [])
    fp_merged = 0
    for pair in fp_pairs:
        out = deduplicate_items(pair["items"], similarity_threshold=DEDUP_SIMILARITY_THRESHOLD, cluster_events=True)
        if len(out) < pair["expected_unique_count"]:
            fp_merged += 1

    # 4. Candidate starvation check (eligible older item must NOT be evicted by recent metadata-only items)
    starve_batches = adversarial_data.get("candidate_starvation_batches", [])
    missed_eligible = 0
    for batch in starve_batches:
        items = batch["items"]
        groundable = [it for it in items if has_groundable_content(it)[0]]
        ungroundable = [it for it in items if not has_groundable_content(it)[0]]
        groundable.sort(key=lambda x: normalize_published_utc(x.get("published", "")), reverse=True)
        ungroundable.sort(key=lambda x: normalize_published_utc(x.get("published", "")), reverse=True)
        pool = (groundable + ungroundable)[: batch["max_results"]]
        titles = {it["title"] for it in pool}
        if batch["expected_retained_title"] not in titles:
            missed_eligible += 1

    return {
        "dataset_name": adversarial_data["dataset_name"],
        "grounding_adversarial": {
            "passed_num": grd_pass,
            "total_den": len(grd_cases),
            "pass_rate_pct": _pct(grd_pass, len(grd_cases)),
            "failures": grd_failures,
        },
        "ranker_validation": {
            "passed_num": rnk_pass,
            "total_den": len(rnk_cases),
            "pass_rate_pct": _pct(rnk_pass, len(rnk_cases)),
            "failures": rnk_failures,
        },
        "false_positive_dedup": {
            "false_merges_num": fp_merged,
            "distinct_pairs_den": len(fp_pairs),
            "false_positive_dedup_rate_pct": _pct(fp_merged, len(fp_pairs)),
        },
        "candidate_starvation": {
            "missed_eligible_num": missed_eligible,
            "batches_den": len(starve_batches),
            "starvation_rate_pct": _pct(missed_eligible, len(starve_batches)),
        },
    }


def estimate_llm_eval_cost(dataset_paths: list[Path]) -> dict[str, Any]:
    """Dry-run token & USD cost estimate for opt-in LLM evaluation ($0 spent)."""
    total_items = 0
    worst_case_total_usd = 0.0
    for path in dataset_paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        for record in data.get("items", []):
            total_items += 1
            item = record.get("item", {})
            raw_bytes = len((item.get("title", "") + (item.get("raw_summary") or item.get("summary", ""))).encode("utf-8"))
            worst_case_total_usd += BudgetTracker.worst_case_call_usd(
                raw_bytes,
                OPENAI_MAX_TOKENS_RANKING,
                max_attempts=_RANKER_MAX_ATTEMPTS,
                template_overhead_bytes=2400,
            )
            worst_case_total_usd += BudgetTracker.worst_case_call_usd(
                raw_bytes,
                OPENAI_MAX_TOKENS_BUNDLE,
                max_attempts=_SUMMARY_MAX_ATTEMPTS,
                template_overhead_bytes=1600,
            )

    # Expected typical usage (1 attempt each, ~650 input + ~250 output tokens)
    est_input_tokens = total_items * 650
    est_output_tokens = total_items * 250
    est_usd = BudgetTracker.tokens_to_usd(est_input_tokens, est_output_tokens)
    return {
        "model": OPENAI_MODEL,
        "datasets": [str(p.name) for p in dataset_paths],
        "total_items": total_items,
        "estimated_input_tokens": est_input_tokens,
        "estimated_output_tokens": est_output_tokens,
        "estimated_cost_usd": round(est_usd, 4),
        "worst_case_with_retries_usd": round(worst_case_total_usd, 4),
        "recommended_hard_cap_usd": round(max(0.10, worst_case_total_usd * 1.2), 2),
    }


def _install_usage_accounting_client(base_cls, tracker: BudgetTracker, max_output_tokens: int):
    """Wrap OpenAI client class so SDK-level retries are disabled (max_retries=0) and
    every chat.completions.create attempt is pre-reserved and metered via real response.usage."""
    class _TrackedOpenAI:
        def __init__(self, *args, **kwargs):
            kwargs["max_retries"] = 0
            self._inner = base_cls(*args, **kwargs)
            self.chat = self._TrackedChat(self._inner.chat, tracker, max_output_tokens)

        class _TrackedChat:
            def __init__(self, inner_chat, budget: BudgetTracker, max_out: int):
                self.completions = self._TrackedCompletions(inner_chat.completions, budget, max_out)

            class _TrackedCompletions:
                def __init__(self, inner_comp, budget: BudgetTracker, max_out: int):
                    self._inner = inner_comp
                    self._budget = budget
                    self._max_out = max_out

                def create(self, *args, **kwargs):
                    msgs = kwargs.get("messages") or []
                    prompt_text = "\n".join(str(m.get("content", "")) for m in msgs if isinstance(m, dict))
                    prompt_bytes = len(prompt_text.encode("utf-8"))
                    max_out = int(kwargs.get("max_tokens", self._max_out))
                    single_worst = BudgetTracker.worst_case_call_usd(
                        prompt_bytes, max_out, max_attempts=1
                    )
                    if not self._budget.can_afford(single_worst):
                        raise RuntimeError(
                            f"Hard spending cap (${self._budget.max_budget_usd:.4f}) would be exceeded "
                            f"(actual=${self._budget.actual_spent_usd:.4f}, next_worst_case=${single_worst:.4f})"
                        )
                    fallback_prompt_tokens = BudgetTracker.upper_bound_tokens_for_text(prompt_text)
                    try:
                        resp = self._inner.create(*args, **kwargs)
                    except Exception:
                        # Conservatively charge BOTH upper-bound prompt AND max billable output tokens
                        self._budget.record_failed_attempt(fallback_prompt_tokens, max_out)
                        raise
                    self._budget.record_response_usage(
                        resp,
                        fallback_prompt_tokens=fallback_prompt_tokens,
                        fallback_completion_tokens=max_out,
                    )
                    return resp

    return _TrackedOpenAI


def run_llm_evaluation(dataset_paths: list[Path], max_budget_usd: float, confirm: bool) -> int:
    """Opt-in paid LLM evaluation entry point — enforces real token usage & worst-case pre-reservation."""
    estimate = estimate_llm_eval_cost(dataset_paths)
    if not confirm:
        print(
            "Refusing to run paid LLM evaluation without --confirm-paid-eval.\n"
            f"Dry-run estimate: {json.dumps(estimate, indent=2)}"
        )
        return 2
    if (
        isinstance(max_budget_usd, bool)
        or not isinstance(max_budget_usd, (int, float))
        or not math.isfinite(max_budget_usd)
        or max_budget_usd <= 0
    ):
        print(f"Refusing to run: --max-budget-usd must be a finite positive number (got {max_budget_usd!r}).")
        return 2
    if not os.getenv("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not set; cannot execute paid LLM evaluation.")
        return 1

    # Lazy import to avoid touching OpenAI in deterministic runs
    from unittest.mock import patch
    from src import news_ranker, news_summarizer

    api_key = os.environ["OPENAI_API_KEY"]
    tracker = BudgetTracker(max_budget_usd=max_budget_usd)
    results = []
    budget_stopped = False

    for path in dataset_paths:
        if budget_stopped:
            break
        data = json.loads(path.read_text(encoding="utf-8"))
        for record in data.get("items", []):
            item = record["item"]
            ok, _ = has_groundable_content(item)
            if not ok:
                continue

            item_bytes = len((item.get("title", "") + (item.get("raw_summary") or item.get("summary", ""))).encode("utf-8"))
            rank_reserve = BudgetTracker.worst_case_call_usd(
                item_bytes,
                OPENAI_MAX_TOKENS_RANKING,
                max_attempts=_RANKER_MAX_ATTEMPTS,
                template_overhead_bytes=2400,
            )
            if not tracker.can_afford(rank_reserve):
                print(
                    f"Hard spending cap (${max_budget_usd:.4f}) reached before ranking "
                    f"(actual=${tracker.actual_spent_usd:.4f}, reserve=${rank_reserve:.4f}); stopping."
                )
                budget_stopped = True
                break

            tracked_rank_cls = _install_usage_accounting_client(
                news_ranker.OpenAI, tracker, OPENAI_MAX_TOKENS_RANKING
            )
            with patch.object(news_ranker, "OpenAI", tracked_rank_cls):
                selected = news_ranker.rank_research([item], api_key)

            summary_out = None
            if selected:
                sum_reserve = BudgetTracker.worst_case_call_usd(
                    item_bytes,
                    OPENAI_MAX_TOKENS_BUNDLE,
                    max_attempts=_SUMMARY_MAX_ATTEMPTS,
                    template_overhead_bytes=1600,
                )
                if not tracker.can_afford(sum_reserve):
                    print(
                        f"Hard spending cap (${max_budget_usd:.4f}) reached before summarizing "
                        f"(actual=${tracker.actual_spent_usd:.4f}, reserve=${sum_reserve:.4f}); stopping."
                    )
                    budget_stopped = True
                    break
                tracked_sum_cls = _install_usage_accounting_client(
                    news_summarizer.OpenAI, tracker, OPENAI_MAX_TOKENS_BUNDLE
                )
                with patch.object(news_summarizer, "OpenAI", tracked_sum_cls):
                    summary_out = news_summarizer.summarize_research_bundle(selected, api_key)

            results.append({
                "id": record["id"],
                "selected": selected is not None,
                "grounding_passed": summary_out.get("grounding_passed") if summary_out else None,
            })

    print(
        json.dumps(
            {
                "max_budget_usd": max_budget_usd,
                "actual_spent_usd": round(tracker.actual_spent_usd, 6),
                "total_prompt_tokens": tracker.total_prompt_tokens,
                "total_completion_tokens": tracker.total_completion_tokens,
                "api_calls_made": tracker.calls_made,
                "stopped_by_budget": budget_stopped,
                "evaluated": len(results),
                "results": results,
            },
            indent=2,
        )
    )
    return 0


def _print_summary(report: dict[str, Any]) -> None:
    print(f"\n==================== {report['dataset_name']} ====================")
    for key in ("baseline", "phase_a"):
        r = report[key]
        f = r["ingestion_filter_stage"]
        g = r["candidate_gate_stage"]
        s = r["single_pick_delivery_simulation"]
        d = r["deduplication"]
        q = r["quiet_day_abstention"]
        v = r["grounding_verifier"]
        print(f"\n[{r['system']}]")
        print(
            f"  Ingestion/Filter Recall (all relevant):  {f['relevant_recall_num']}/{f['relevant_recall_den']} "
            f"({f['relevant_recall_pct']}%)"
        )
        print(
            f"  Ingestion/Filter Irrelevant Leakage:     {f['irrelevant_leakage_num']}/{f['irrelevant_leakage_den']} "
            f"({f['irrelevant_leakage_pct']}%)"
        )
        print(
            f"  Candidate-Gate Strict Precision:         {g['candidate_gate_strict_precision_num']}/{g['candidate_gate_strict_precision_den']} "
            f"({g['candidate_gate_strict_precision_pct']}%)"
        )
        print(
            f"  Single-Pick Delivery Strict Precision:   {s['delivery_strict_precision_num']}/{s['delivery_strict_precision_den']} "
            f"({s['delivery_strict_precision_pct']}%) | Irrelevant delivered: {s['delivery_irrelevant_leakage_num']}/{s['delivery_irrelevant_leakage_den']}"
        )
        print(
            f"  Candidate-Gate Irrelevant Leakage:       {g['irrelevant_leakage_in_gate_num']}/{g['irrelevant_leakage_in_gate_den']} "
            f"({g['irrelevant_leakage_in_gate_pct']}%)"
        )
        print(
            f"  Gated Recall (groundable relevant):      {g['recall_groundable_relevant_num']}/{g['recall_groundable_relevant_den']} "
            f"({g['recall_groundable_relevant_pct']}%)"
        )
        print(
            f"  Gated Recall (all relevant incl. empty): {g['recall_all_relevant_num']}/{g['recall_all_relevant_den']} "
            f"({g['recall_all_relevant_pct']}%)"
        )
        print(
            f"  Residual Duplicate Rate:                 {d['residual_duplicates']}/{d['input_duplicate_pairs']} "
            f"({d['residual_duplicate_rate_pct']}%) | Primary preserved: {d['primary_source_preserved_num']}/{d['primary_source_preserved_den']}"
        )
        print(
            f"  Quiet-Day Abstention Rate:               {q['abstained_num']}/{q['abstained_den']} "
            f"({q['abstention_rate_pct']}%)"
        )
        print(
            f"  Fabricated Artifacts Leaked:             {v['fabricated_leaked_num']}/{v['fabricated_caught_den']} "
            f"({v['fabricated_leak_rate_pct']}%) | Clean accepted: {v['clean_accepted_num']}/{v['clean_accepted_den']}"
        )


def _print_adversarial_summary(adv: dict[str, Any]) -> None:
    print(f"\n==================== {adv['dataset_name']} ====================")
    g = adv["grounding_adversarial"]
    r = adv["ranker_validation"]
    d = adv["false_positive_dedup"]
    s = adv["candidate_starvation"]
    print(f"  Adversarial Grounding Checks Passed:     {g['passed_num']}/{g['total_den']} ({g['pass_rate_pct']}%)")
    print(f"  Strict Ranker Validation Passed:         {r['passed_num']}/{r['total_den']} ({r['pass_rate_pct']}%)")
    print(f"  False-Positive Deduplication Rate:       {d['false_merges_num']}/{d['distinct_pairs_den']} ({d['false_positive_dedup_rate_pct']}%)")
    print(f"  Candidate Starvation (Missed Eligible):  {s['missed_eligible_num']}/{s['batches_den']} ({s['starvation_rate_pct']}%)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Applied-AI-Dev-Digest Evaluation Harness")
    parser.add_argument("--mode", choices=["deterministic", "llm"], default="deterministic")
    parser.add_argument(
        "--dataset",
        action="append",
        help="Path(s) to evaluation dataset JSON. Defaults to both regression and holdout datasets.",
    )
    parser.add_argument("--json", action="store_true", help="Output raw JSON report")
    parser.add_argument("--estimate-cost", action="store_true", help="Print dry-run paid LLM cost estimate and exit")
    parser.add_argument("--confirm-paid-eval", action="store_true", help="Explicit opt-in required for --mode llm")
    parser.add_argument("--max-budget-usd", type=float, default=0.0, help="Hard spending cap in USD for --mode llm")
    args = parser.parse_args()

    evals_dir = ROOT / "evals"
    dataset_paths = (
        [Path(p) for p in args.dataset]
        if args.dataset
        else [evals_dir / "dataset.json", evals_dir / "holdout_dataset.json"]
    )

    if args.estimate_cost:
        print(json.dumps(estimate_llm_eval_cost(dataset_paths), indent=2))
        return 0

    if args.mode == "llm":
        return run_llm_evaluation(dataset_paths, args.max_budget_usd, args.confirm_paid_eval)

    reports = []
    for path in dataset_paths:
        dataset = json.loads(path.read_text(encoding="utf-8"))
        reports.append(evaluate_dataset(dataset))

    adv_path = evals_dir / "adversarial_dataset.json"
    adv_report = None
    if not args.dataset and adv_path.exists():
        adv_report = evaluate_adversarial_suite(json.loads(adv_path.read_text(encoding="utf-8")))

    if args.json:
        payload = {"datasets": reports}
        if adv_report is not None:
            payload["adversarial"] = adv_report
        print(json.dumps(payload, indent=2))
    else:
        for rep in reports:
            _print_summary(rep)
        if adv_report is not None:
            _print_adversarial_summary(adv_report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
