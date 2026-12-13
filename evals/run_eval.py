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
import os
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ai_text import sanitize_prompt_text
from src.constants import DEDUP_SIMILARITY_THRESHOLD, EXCLUDE_KEYWORDS, OPENAI_MODEL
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

# Approximate gpt-4o-mini list pricing ($ per 1M tokens) for cost estimation only
_EST_INPUT_USD_PER_1M = 0.15
_EST_OUTPUT_USD_PER_1M = 0.60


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

        # 5. Grounding verifier (fabricated URLs & commands)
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
            "Deterministic evaluation measures filtering, deduplication, quality/grounding gating, quiet-day abstention, and URL/command verification at $0 cost.",
            "Phase A intentionally fails closed on historical items whose RSS/HN snapshot contained 0-char or metadata-only summaries (e.g. DeepSeek-V4, Anthropic Postmortem, Decoupled DiLoCo); full source extraction is scoped to Phase B.",
            "End-to-end LLM ranking/summarization claim factuality requires the opt-in paid LLM runner after Phase B and explicit budget approval.",
            "Do not treat regression-dataset metrics alone as proof of production generalization; always inspect independent holdout results separately.",
        ],
    }


def estimate_llm_eval_cost(dataset_paths: list[Path]) -> dict[str, Any]:
    """Dry-run token & USD cost estimate for opt-in LLM evaluation ($0 spent)."""
    total_items = 0
    for path in dataset_paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        total_items += len(data.get("items", []))

    # Estimate ~600 input tokens + ~220 output tokens per ranked/summarized item (upper bound)
    est_input_tokens = total_items * 650
    est_output_tokens = total_items * 250
    est_usd = (est_input_tokens / 1_000_000) * _EST_INPUT_USD_PER_1M + (
        est_output_tokens / 1_000_000
    ) * _EST_OUTPUT_USD_PER_1M
    return {
        "model": OPENAI_MODEL,
        "datasets": [str(p.name) for p in dataset_paths],
        "total_items": total_items,
        "estimated_input_tokens": est_input_tokens,
        "estimated_output_tokens": est_output_tokens,
        "estimated_cost_usd": round(est_usd, 4),
        "recommended_hard_cap_usd": round(max(0.10, est_usd * 3), 2),
    }


def run_llm_evaluation(dataset_paths: list[Path], max_budget_usd: float, confirm: bool) -> int:
    """Opt-in paid LLM evaluation entry point — refuses to run without explicit confirmation."""
    estimate = estimate_llm_eval_cost(dataset_paths)
    if not confirm:
        print(
            "Refusing to run paid LLM evaluation without --confirm-paid-eval.\n"
            f"Dry-run estimate: {json.dumps(estimate, indent=2)}"
        )
        return 2
    if max_budget_usd <= 0 or estimate["estimated_cost_usd"] > max_budget_usd:
        print(
            f"Refusing to run: estimated cost ${estimate['estimated_cost_usd']:.4f} exceeds "
            f"--max-budget-usd=${max_budget_usd:.4f}."
        )
        return 2
    if not os.getenv("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not set; cannot execute paid LLM evaluation.")
        return 1

    # Lazy import to avoid touching OpenAI in deterministic runs
    from src.news_ranker import rank_research
    from src.news_summarizer import summarize_research_bundle

    api_key = os.environ["OPENAI_API_KEY"]
    spent_usd = 0.0
    results = []
    for path in dataset_paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        for record in data.get("items", []):
            if spent_usd >= max_budget_usd:
                print(f"Hard spending cap (${max_budget_usd:.4f}) reached; stopping early.")
                break
            item = record["item"]
            ok, _ = has_groundable_content(item)
            if not ok:
                continue
            selected = rank_research([item], api_key)
            spent_usd += (600 / 1_000_000) * _EST_INPUT_USD_PER_1M + (150 / 1_000_000) * _EST_OUTPUT_USD_PER_1M
            summary_out = None
            if selected and spent_usd < max_budget_usd:
                summary_out = summarize_research_bundle(selected, api_key)
                spent_usd += (700 / 1_000_000) * _EST_INPUT_USD_PER_1M + (300 / 1_000_000) * _EST_OUTPUT_USD_PER_1M
            results.append({
                "id": record["id"],
                "selected": selected is not None,
                "grounding_passed": summary_out.get("grounding_passed") if summary_out else None,
            })

    print(json.dumps({"estimated_spent_usd": round(spent_usd, 4), "evaluated": len(results), "results": results}, indent=2))
    return 0


def _print_summary(report: dict[str, Any]) -> None:
    print(f"\n==================== {report['dataset_name']} ====================")
    for key in ("baseline", "phase_a"):
        r = report[key]
        f = r["ingestion_filter_stage"]
        g = r["ranking_and_grounding_gate"]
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
            f"  Gated Strict Precision:                  {g['strict_precision_num']}/{g['strict_precision_den']} "
            f"({g['strict_precision_pct']}%)"
        )
        print(
            f"  Gated Irrelevant Leakage (of selected):  {g['irrelevant_leakage_in_selected_num']}/{g['irrelevant_leakage_in_selected_den']} "
            f"({g['irrelevant_leakage_in_selected_pct']}%)"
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
            f"  Fabricated URL/Cmd Leaked:               {v['fabricated_leaked_num']}/{v['fabricated_caught_den']} "
            f"({v['fabricated_leak_rate_pct']}%) | Clean accepted: {v['clean_accepted_num']}/{v['clean_accepted_den']}"
        )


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

    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        for rep in reports:
            _print_summary(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
