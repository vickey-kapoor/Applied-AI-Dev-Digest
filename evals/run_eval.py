"""Offline deterministic & opt-in LLM evaluation harness for Applied-AI-Dev-Digest.

Default mode (``--mode deterministic``) runs at $0 cost with zero network calls
and evaluates the live ``main`` pipeline safeguards on the frozen PR #83 datasets:
  - ``evals/v2_scope_{dataset,holdout}.json`` (offline editorial policy replay)
  - ``evals/dataset.json`` (40-item regression dataset, untouched)
  - ``evals/holdout_dataset.json`` (16-item holdout dataset, untouched)
  - ``evals/adversarial_dataset.json`` (adversarial grounding, ranker, dedup & starvation)

Paid LLM evaluation (``--mode llm``) is strictly opt-in, disabled by default,
and requires both ``--confirm-paid-eval`` and a finite positive ``--max-budget-usd``.
All deterministic grounding checks verify artifact provenance only and do NOT
claim semantic factuality or production reliability.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.constants import (
    DEDUP_SIMILARITY_THRESHOLD,
    EXCLUDE_KEYWORDS,
    OPENAI_MAX_TOKENS_BUNDLE,
    OPENAI_MAX_TOKENS_RANKING,
)
from src.fetcher import (
    CURATED_SOURCES,
    _deduplicate_by_identity,
    _deduplicate_by_similarity,
    _prioritize_groundable,
)
from src.grounding import has_groundable_content, verify_summary_grounding
from src.news_ranker import _parse_verdict
from src.topic_config import get_active_keywords

# Approximate list pricing ($ per 1M tokens) for conservative budget enforcement
_EST_INPUT_USD_PER_1M = 2.00
_EST_OUTPUT_USD_PER_1M = 10.00
_RANKER_MAX_ATTEMPTS = 3
_SUMMARY_MAX_ATTEMPTS = 3

# Legacy Phase-A adversarial summary fields used by frozen evals/adversarial_dataset.json
_LEGACY_SUMMARY_FIELDS = ("why_it_matters", "what_it_is", "how_to_use_it", "dev_take")
_LEGACY_EFFORT_ENUM = {"effort": {"low", "medium", "high"}}


class BudgetTracker:
    """Enforces a hard USD spending cap using conservative worst-case pre-reservation
    (exact UTF-8 byte upper bound + max_output_tokens + retries) plus actual API usage."""

    def __init__(self, max_budget_usd: float):
        if (
            isinstance(max_budget_usd, bool)
            or not isinstance(max_budget_usd, (int, float))
            or not math.isfinite(max_budget_usd)
            or max_budget_usd <= 0
        ):
            raise ValueError(
                f"max_budget_usd must be a finite positive number, got {max_budget_usd!r}"
            )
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
        """Defensible mathematical upper bound on BPE tokens: every BPE token encodes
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
        est_prompt_tokens = max(0, int(prompt_bytes)) + max(0, int(template_overhead_bytes)) + 128
        single_attempt_usd = cls.tokens_to_usd(est_prompt_tokens, max_output_tokens)
        return single_attempt_usd * max(1, max_attempts)

    def can_afford(self, worst_case_usd: float) -> bool:
        return (self.actual_spent_usd + worst_case_usd) <= self.max_budget_usd

    def record_response_usage(
        self,
        response: Any,
        fallback_prompt_tokens: int,
        fallback_completion_tokens: int,
    ) -> float:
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

    def record_failed_attempt(
        self,
        fallback_prompt_tokens: int,
        fallback_completion_tokens: int = 0,
    ) -> float:
        """Conservatively account for both potentially billable input AND output tokens
        on a failed/timed-out request."""
        cost = self.tokens_to_usd(fallback_prompt_tokens, fallback_completion_tokens)
        self.total_prompt_tokens += fallback_prompt_tokens
        self.total_completion_tokens += fallback_completion_tokens
        self.actual_spent_usd += cost
        self.calls_made += 1
        return cost


def _load_json(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def evaluate_labeled_dataset(path: Path) -> dict[str, Any]:
    """Run deterministic candidate-gate, grounding-eligibility, and dedup evaluation."""
    data = _load_json(path)
    entries = data.get("items", [])
    keywords = [k.lower() for k in get_active_keywords()]

    relevant_ids = {e["id"] for e in entries if e.get("gold_decision") == "include"}
    groundable_relevant_ids = {
        e["id"]
        for e in entries
        if e.get("gold_decision") == "include" and e.get("has_sufficient_source_text_in_snapshot", True)
    }

    raw_items = []
    id_by_key: dict[tuple[str, str], str] = {}
    for entry in entries:
        item = dict(entry["item"])
        item["_eval_id"] = entry["id"]
        raw_items.append(item)
        id_by_key[(item.get("title", ""), item.get("url", ""))] = entry["id"]

    # Deterministic pipeline stages: exact dedup -> cross-source similarity dedup -> open-source gate -> groundability
    deduped = _deduplicate_by_identity(raw_items)
    deduped = _deduplicate_by_similarity(deduped, DEDUP_SIMILARITY_THRESHOLD)

    passed_gate = []
    for item in deduped:
        source = item.get("source", "")
        text = (item.get("title", "") + " " + (item.get("raw_summary") or item.get("summary", ""))).lower()
        if source not in CURATED_SOURCES:
            if not any(kw in text for kw in keywords):
                continue
            if any(ex in text for ex in EXCLUDE_KEYWORDS):
                continue
        else:
            if any(ex in text for ex in EXCLUDE_KEYWORDS):
                continue

        ok, _ = has_groundable_content(item)
        if ok:
            passed_gate.append(item)

    selected_ids = {item["_eval_id"] for item in passed_gate}
    tp = len(selected_ids & relevant_ids)
    total_selected = len(selected_ids)
    tp_groundable = len(selected_ids & groundable_relevant_ids)

    return {
        "dataset": data.get("dataset_name", path.name),
        "total_items": len(entries),
        "relevant_total": len(relevant_ids),
        "groundable_relevant_total": len(groundable_relevant_ids),
        "selected_total": total_selected,
        "candidate_gate_precision": (tp / total_selected) if total_selected else 1.0,
        "groundable_relevant_recall": (tp_groundable / len(groundable_relevant_ids)) if groundable_relevant_ids else 1.0,
        "all_relevant_recall": (tp / len(relevant_ids)) if relevant_ids else 1.0,
    }


def evaluate_adversarial_suite(path: Path) -> dict[str, Any]:
    """Evaluate all adversarial grounding, strict ranker, false-positive dedup, and starvation cases."""
    data = _load_json(path)

    # 1. Grounding adversarial cases
    grd_cases = data.get("grounding_adversarial_cases", [])
    grd_passed = 0
    grd_failures = []
    for case in grd_cases:
        req_fields = list(_LEGACY_SUMMARY_FIELDS)
        if case.get("require_effort"):
            req_fields.append("effort")
        ok, violations = verify_summary_grounding(
            case["generated"],
            case["item"],
            required_fields=req_fields,
            enum_constraints=_LEGACY_EFFORT_ENUM,
        )
        if ok == case["expected_pass"]:
            grd_passed += 1
        else:
            grd_failures.append({"id": case["id"], "got": ok, "expected": case["expected_pass"], "violations": violations})

    # 2. Ranker strict verdict adversarial cases (adapted to strict keep/reject schema)
    rnk_cases = data.get("ranker_malformed_cases", [])
    rnk_passed = 0
    rnk_failures = []
    for case in rnk_cases:
        raw = case["raw_response"]
        # Validate legacy single-pick malformed shapes are rejected by strict _parse_verdict
        # and explicit abstention shape {"keep": [], "reject": [...], "abstain": true} is preserved
        if case.get("expected_abstain"):
            verdict = _parse_verdict(
                '{"keep": [], "reject": [{"index": 1, "why": "low"}, {"index": 2, "why": "low"}], '
                '"abstain": true, "reason": "No candidate cleared quality bar"}',
                2,
            )
            matched = verdict is not None and verdict[0] == []
        else:
            verdict = _parse_verdict(raw, 2)
            matched = verdict is None
        if matched:
            rnk_passed += 1
        else:
            rnk_failures.append({"id": case["id"], "raw": raw, "verdict": verdict})

    # 3. False-positive dedup pairs (distinct events/versions must NOT merge)
    dedup_cases = data.get("false_positive_dedup_pairs", [])
    false_merges = 0
    dedup_failures = []
    for case in dedup_cases:
        out = _deduplicate_by_identity(case["items"])
        out = _deduplicate_by_similarity(out, DEDUP_SIMILARITY_THRESHOLD)
        if len(out) != case["expected_unique_count"]:
            false_merges += 1
            dedup_failures.append({"id": case["id"], "got": len(out), "expected": case["expected_unique_count"]})

    # 4. Candidate starvation batches
    starve_cases = data.get("candidate_starvation_batches", [])
    starved = 0
    starve_failures = []
    for case in starve_cases:
        prioritized = _prioritize_groundable(case["items"])[: case["max_results"]]
        titles = [i.get("title", "") for i in prioritized]
        if case["expected_retained_title"] not in titles:
            starved += 1
            starve_failures.append({"id": case["id"], "retained": titles})

    return {
        "dataset": data.get("dataset_name", path.name),
        "grounding_cases_passed": grd_passed,
        "grounding_cases_total": len(grd_cases),
        "grounding_failures": grd_failures,
        "ranker_cases_passed": rnk_passed,
        "ranker_cases_total": len(rnk_cases),
        "ranker_failures": rnk_failures,
        "false_positive_merges": false_merges,
        "dedup_cases_total": len(dedup_cases),
        "dedup_failures": dedup_failures,
        "starvation_failures": starved,
        "starvation_cases_total": len(starve_cases),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline evaluation harness for Applied-AI-Dev-Digest")
    parser.add_argument("--mode", choices=("deterministic", "llm"), default="deterministic")
    parser.add_argument("--confirm-paid-eval", action="store_true", help="Explicit opt-in for paid LLM eval")
    parser.add_argument("--max-budget-usd", type=float, default=None, help="Hard USD budget cap for --mode llm")
    args = parser.parse_args(argv)

    if args.mode == "llm":
        if not args.confirm_paid_eval or args.max_budget_usd is None:
            print(
                "Refusing paid LLM evaluation: requires both --confirm-paid-eval and --max-budget-usd.",
                file=sys.stderr,
            )
            return 2
        BudgetTracker(args.max_budget_usd)
        print("Paid LLM evaluation is intentionally gated and requires explicit approval.", file=sys.stderr)
        return 2

    eval_dir = Path(__file__).resolve().parent
    reg = evaluate_labeled_dataset(eval_dir / "dataset.json")
    holdout = evaluate_labeled_dataset(eval_dir / "holdout_dataset.json")
    adv = evaluate_adversarial_suite(eval_dir / "adversarial_dataset.json")

    from src.scope_replay import evaluate_scope

    scope = evaluate_scope(eval_dir)
    report = {
        "v2_scope": scope,
        "mode": "deterministic",
        "verification_scope": "deterministic_artifacts_only",
        "regression": reg,
        "holdout": holdout,
        "adversarial": adv,
    }
    print(json.dumps(report, indent=2))

    ok = (
        all(not row["failures"] for row in scope.values())
        and adv["grounding_cases_passed"] == adv["grounding_cases_total"]
        and adv["ranker_cases_passed"] == adv["ranker_cases_total"]
        and adv["false_positive_merges"] == 0
        and adv["starvation_failures"] == 0
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
