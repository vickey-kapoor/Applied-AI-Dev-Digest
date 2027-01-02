"""Rank AI lab developments by significance using OpenAI."""

import json
import math
import re

from openai import OpenAI

from src.ai_text import (
    UNTRUSTED_DATA_RULE,
    new_block_nonce,
    sanitize_prompt_text,
    untrusted_block,
)
from src.constants import (
    OPENAI_MODEL_RANKING,
    OPENAI_MAX_TOKENS_RANKING,
    OPENAI_REASONING_EFFORT,
)
from src.logger import get_logger
from src.openai_call import call_json, json_schema_format, reply_text, unique_fields
from src.utils.retry import retry_with_backoff

logger = get_logger(__name__)
_sanitize_text = sanitize_prompt_text

# Distinguishes intentional abstention ("abstained") from operational/parse failure ("operational_error")
_LAST_RANKING_OUTCOME: tuple[str, str] = ("none", "")


def reset_last_ranking_outcome() -> None:
    """Reset recorded ranking outcome before invoking rank_news_ranked."""
    global _LAST_RANKING_OUTCOME
    _LAST_RANKING_OUTCOME = ("none", "")


def get_last_ranking_outcome() -> tuple[str, str]:
    """Return (status, detail) from the most recent rank_news_ranked call.

    Status is one of: ``selected``, ``abstained``, ``operational_error``, or ``none``.
    """
    return _LAST_RANKING_OUTCOME


# The verdict's shape, enforced by the API rather than hoped for.
#
# JSON mode (PR #33) guarantees the reply parses as JSON, not that it carries
# the keys the prompt asked for, and the cost of the wrong keys here is the
# whole editorial filter: _parse_verdict returns None and the digest drops to
# date order, which reads to the reader exactly like a ranked one. A strict
# schema removes that failure instead of tolerating it. _parse_verdict stays,
# because openai_call downgrades to JSON mode for a model that will not take a
# schema, and because it is what reads the verdict either way.
#
# "line" and "why" are required rather than optional: strict mode requires
# every property to be required, and a model with nothing to say fills them
# with an empty string, which the parser already treats as no note.
RANKING_SCHEMA = {
    "type": "object",
    "properties": {
        "keep": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "line": {"type": "string"},
                    "launch": {"type": "string"},
                },
                "required": ["index", "line", "launch"],
                "additionalProperties": False,
            },
        },
        "reject": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "why": {"type": "string"},
                },
                "required": ["index", "why"],
                "additionalProperties": False,
            },
        },
        "reason": {"type": "string"},
    },
    "required": ["keep", "reject", "reason"],
    "additionalProperties": False,
}


@retry_with_backoff(exceptions=(Exception,))
def _call_openai_ranking(client: OpenAI, prompt: str):
    """Make an OpenAI API call for ranking with retry logic."""
    return call_json(
        client,
        model=OPENAI_MODEL_RANKING,
        prompt=prompt,
        max_output_tokens=OPENAI_MAX_TOKENS_RANKING,
        response_format=json_schema_format("ranking_verdict", RANKING_SCHEMA),
        temperature=0,
        reasoning_effort=OPENAI_REASONING_EFFORT,
    )


_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def _json_candidates(content: str):
    """Accept a single JSON verdict, optionally fenced or introduced by prose."""
    text = content.strip()
    yield text

    if text.startswith(("{", "[")):
        return
    fenced = _FENCE.fullmatch(text)
    if fenced:
        yield fenced.group(1).strip()
        return
    if "```" in text:
        return

    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        yield text[start : end + 1]


def _strict_index(value: object, count: int) -> int | None:
    """Return 0-based index ONLY for strict 1-based integers (no bools, floats, or junk)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    idx = value - 1
    return idx if 0 <= idx < count else None


def _strict_score(value: object) -> float | None:
    """Validate optional score is a finite number in [0, 10] (no bools, strings, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= 10:
        return None
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 10.0:
        return None
    return fval


def _verdict_object(content: str) -> dict | None:
    """Return the first JSON value in the reply when it is an object."""
    for candidate in _json_candidates(content):
        try:
            value = json.loads(candidate, object_pairs_hook=unique_fields)
        except (ValueError, TypeError):
            continue
        return value if isinstance(value, dict) else None
    return None


def _parse_verdict(
    content: str, count: int
) -> tuple[list[int], dict[int, str], list[tuple[int, str]]] | None:
    """Strictly parse the model's keep/reject verdict into 0-based indices.

    Returns (kept_in_order, {index: headline_line}, [(rejected_index, why)]), or
    None when the reply is malformed so callers FAIL CLOSED rather than falling
    back to date order.

    Strict validation rules:
    - Requires a JSON object (bare numbers, bare arrays, and prose fail closed).
    - Accepts documented ``{"keep": [...], "reject": [...]}`` (with optional ``reason``).
    - Every ``keep`` and ``reject`` index must be a strict integer in ``1..count``
      (no booleans, floats like 1.9, or non-numeric strings).
    - If a ``score`` field is supplied on an entry or top-level object, it must be
      a finite number in ``[0, 10]``.
    - If top-level ``abstain`` is supplied, it must be a boolean consistent with
      the keep list (``abstain=True`` requires an empty keep list).
    - Unjudged items are NEVER silently auto-kept (fail closed).
    """
    if not isinstance(content, str) or not content.strip():
        return None

    parsed = _verdict_object(content)
    if parsed is None:
        return None

    if set(parsed) - {"keep", "reject", "reason", "score", "abstain"}:
        return None
    if "reason" in parsed and not isinstance(parsed["reason"], str):
        return None
    if "score" in parsed and _strict_score(parsed["score"]) is None:
        return None

    abstain = parsed.get("abstain")
    if "abstain" in parsed and not isinstance(abstain, bool):
        return None

    if "keep" not in parsed:
        return None

    raw_keep = parsed.get("keep")
    if not isinstance(raw_keep, list):
        return None

    raw_reject = parsed.get("reject", [])
    if not isinstance(raw_reject, list):
        return None

    kept: list[int] = []
    seen_kept: set[int] = set()
    notes: dict[int, str] = {}
    for entry in raw_keep:
        note = ""
        if isinstance(entry, dict):
            if set(entry) - {"index", "line", "score", "launch"}:
                return None
            if not isinstance(entry.get("launch", ""), str):
                return None
            if "index" not in entry:
                return None
            if "score" in entry and _strict_score(entry["score"]) is None:
                return None
            raw_idx = entry.get("index")
            raw_line = entry.get("line", "")
            if not isinstance(raw_line, str):
                return None
            note = (raw_line or "").strip()
        else:
            raw_idx = entry

        idx = _strict_index(raw_idx, count)
        if idx is None:
            return None
        if idx in seen_kept:
            return None
        seen_kept.add(idx)
        kept.append(idx)
        if note:
            notes[idx] = note

    if abstain is not None and abstain == bool(kept):
        return None

    rejected: list[tuple[int, str]] = []
    seen_rejected: set[int] = set()
    for entry in raw_reject:
        if isinstance(entry, dict):
            if set(entry) - {"index", "why", "score"}:
                return None
            if "score" in entry and _strict_score(entry["score"]) is None:
                return None
            if "index" not in entry:
                return None
            raw_idx = entry.get("index")
            raw_why = entry.get("why", "")
            if not isinstance(raw_why, str):
                return None
            why = (raw_why or "").strip()
        else:
            raw_idx = entry
            why = ""

        idx = _strict_index(raw_idx, count)
        if idx is None:
            return None
        if idx in seen_kept or idx in seen_rejected:
            return None
        seen_rejected.add(idx)
        rejected.append((idx, why))

    # An empty keep list is a valid explicit abstention ONLY when every candidate was
    # explicitly rejected OR explicit `abstain: true` with a non-empty `reason` was given.
    # An incomplete verdict (e.g. `{"keep": [], "reject": []}` on 5 items) must fail closed
    # as an operational/parse error rather than being mistaken for a quiet day.
    if not kept and count > 0:
        reason_str = parsed.get("reason")
        explicit_abstain = (
            abstain is True
            and isinstance(reason_str, str)
            and bool(reason_str.strip())
        )
        if len(seen_rejected) < count and not explicit_abstain:
            return None

    if kept and len(seen_kept) + len(seen_rejected) != count:
        return None
    return kept, notes, rejected


# What the ranker is shown per item. The feed summary was the only input here
# and the feeds are not comparable: the Hugging Face blog's carries no
# description at all, Google Research's carries the category label, OpenAI's
# a ~150-character meta description. Items were being rejected for saying
# nothing when it was their feed that had said nothing. main.py now opens
# every candidate's link before ranking, so the article's own opening is
# available; this is how much of it the verdict is worth spending.
#
# Not the whole article: at ~20 candidates the full 12,000-character cap would
# put a quarter of a million characters in one prompt to decide an ordering.
# The opening carries the lede — what shipped, the number, the price — which
# is what this judgement turns on.
RANKING_ARTICLE_CHARS = 900

# The feed summary when there is nothing better.
RANKING_SUMMARY_CHARS = 400


def _describe(item: dict) -> str:
    """The item's labelled text for the ranking prompt, best source first.

    The label is part of the answer: an excerpt that stops mid-sentence reads
    as a truncated article, while the same text under "Summary" reads as a
    complete one that simply says little.

    Sanitization matters more here than it did for feed blurbs — this is the
    body of a third-party web page going into a prompt.
    """
    article = (item.get("article_text") or "").strip()
    if article:
        return f"Article excerpt: {_sanitize_text(article, RANKING_ARTICLE_CHARS)}"
    return f"Summary: {_sanitize_text(item.get('summary', ''), RANKING_SUMMARY_CHARS)}"


def _held_rule(items: list[dict]) -> str:
    """Tell the model which items are held launches, and what may outrank them.

    The list stands outside the item block, so a page cannot claim to be held.
    """
    held = [f"[{i + 1}]" for i, item in enumerate(items) if item.get("held_since")]
    if not held:
        return ""
    return f"""
Held launches: {", ".join(held)}. Each is a model launch you judged worth sending on an earlier day, when another story was sent instead. The reader has not seen it. Do not reject it or rank it lower for being a few days old. Rank it above a new item that is a paper, a technique, a benchmark, a minor feature or a routine tool release. Rank a new item above it only when that item is at least as strong: another model they can use today, or a price, speed or reliability change that affects what they run. Reject it if it is a duplicate or no longer holds up.
"""


def _launch_names(content: str) -> dict[int, str]:
    """Map each kept item the verdict calls a usable launch to its model's name."""
    return {
        entry["index"] - 1: " ".join(entry["launch"].split())
        for entry in (_verdict_object(content) or {}).get("keep", [])
        if isinstance(entry, dict) and entry.get("launch", "").strip()
    }


def rank_news_ranked(items: list[dict], api_key: str) -> list[dict]:
    """
    Order items by usefulness to an applied AI engineer, most useful first.

    Args:
        items: List of candidate item dictionaries
        api_key: OpenAI API key

    The model also decides what to drop. This is the gate that keyword lists
    were doing badly: no list admits "StreetComplete on iOS is now in public
    beta" while rejecting "Introducing SynthID Bio", but a model asked whether
    an applied engineer should see an item gets both right. Rejections are
    logged with the model's reason so its judgement is visible and tunable.

    Args:
        items: List of candidate item dictionaries
        api_key: OpenAI API key

    Returns:
        The items worth sending, most useful first. Empty if the model rejected
        all of them — a short digest beats a padded one, and the caller sends
        nothing. Operational failures also return an empty list and set
        get_last_ranking_outcome() to report the failure for retry.
    """
    global _LAST_RANKING_OUTCOME
    _LAST_RANKING_OUTCOME = ("none", "")

    if not items:
        raise ValueError("No items to rank")

    # No shortcut for a single candidate. The screen below — "reject anything
    # off-domain, pure marketing, a bare version bump, be willing to reject all
    # of it" — is the only thing standing between a thin day and a digest about
    # an electricity-grid programme, and a pool of exactly one is when it is
    # needed most, not when it can be skipped. The pool reached exactly one
    # item on 10 of the 90 days in data/digests.json. One extra model call on
    # those days buys the same editorial judgement every other day gets, and a
    # rejection is a silent abstention, which main.py already handles.

    client = OpenAI(api_key=api_key)

    # Prepare item summary for the prompt (with sanitization)
    items_text = "\n\n".join(
        f"[{i+1}] Title: {_sanitize_text(r.get('title', ''), 200)}\n"
        f"Source: {_sanitize_text(r.get('source', ''), 50)}\n"
        f"Type: {r.get('type', 'announcement')}\n"
        f"{_describe(r)}"
        for i, r in enumerate(items)
    )

    # The items are third-party text — titles, feed blurbs and the body of
    # whatever page each one links to. They go inside markers carrying an id
    # minted for this call, with the rule above them, so that a page cannot
    # close the block and continue in the prompt's own voice. See src/ai_text.py.
    nonce = new_block_nonce()
    items_block = untrusted_block("ITEMS", items_text, nonce)

    prompt = f"""You are briefing an applied AI engineer: someone who builds production systems on top of models — serving them, evaluating them, wiring them into agents and products.

Your job is to order today's items by how useful each one is to that person.

Rank by what changes their decisions this week, not by what is most significant to the field in the abstract. A frontier capability they cannot access yet matters less to them than a price cut or a faster runtime they can use today.

Prioritize:
1. Something they can use now — a model, endpoint, or open weight they can call or run today, with the availability, limits and pricing that decide whether it fits
2. Shifts in the cost, latency or quality tradeoffs they build against — price cuts, faster inference, longer context, small models closing the gap
3. Serving and tooling releases that change what is practical to run — inference engines, quantization, frameworks, SDKs — when they carry a real capability or performance change
4. Techniques and patterns with evidence behind them — evals, retrieval, fine-tuning, agent architectures — with numbers rather than claims
5. Measured failure modes and caveats — regressions, benchmark flaws, prompt-injection and reliability findings they would otherwise hit themselves
6. Research whose result changes how to build, not only what is known

Deprioritize:
- Frontier-scale news with nothing to act on — training compute deals, datacenter announcements, capability claims with no access
- Commentary, opinion and speculation rather than a first-party announcement
- Reposts and coverage of something announced days ago
- Hiring, funding rounds, partnerships, leadership, legal and policy news
- Marketing with no model, number, or shipping date
- Pure version bumps with no capability or performance change. A library release carrying a real improvement is NOT this — for this reader a throughput win in an inference engine can outrank a model they cannot access.

Prefer first-party announcements over coverage of them. When two items describe the same thing, pick the one closest to the source.
{_held_rule(items)}
{UNTRUSTED_DATA_RULE}

Items:
{items_block}

First decide, for each item, whether an applied AI engineer should see it at all. Reject anything that is off-domain, pure marketing, a bare version bump, or has nothing they could act on — be willing to reject most of the list, and to reject all of it. A short honest digest beats a padded one.

Collapse duplicate coverage. Several items often describe the same thing in different words — a lab's own post and a news write-up of it, or two outlets on one launch. Keep the one closest to the source and reject the others with why "duplicate of N". Judge this on what the items are about, not on how similar their titles look: "Gemini 4 Argon: our next era of frontier intelligence" and "Google launches Gemini 4" are the same story.

Then order the ones worth keeping, most useful first, and write one line for each.

That line is what the reader sees in a list of headlines, so make it carry the point rather than restate the title. "vLLM v0.12 released" tells them nothing; "vLLM 0.12: 2x throughput on MoE models" tells them whether to click. Lead with the concrete change — a number, a price, a capability, a limit. At most 14 words, no trailing period.

For each kept item, also set "launch". If the item announces a new model that developers can use right away, through an API or as open weights, give the model's name and version exactly as the item writes it, such as "Mistral 5", with no other words. Otherwise, including for a waitlist, a consumer app or an update to an existing model, give an empty string.

Return JSON:
{{"keep": [{{"index": N, "line": "what it changes, concretely", "launch": "model name or empty"}}, ...], "reject": [{{"index": N, "why": "a few words"}}, ...], "reason": "one sentence on why the first kept item is the most useful to an applied AI engineer today"}}

Indices are 1-based, and every item must appear in exactly one of the two lists."""

    try:
        response = _call_openai_ranking(client, prompt)

        content, finish_reason = reply_text(response)
        if not content:
            logger.warning(
                "Empty ranking reply (finish_reason=%s) — failing closed (operational error)",
                finish_reason,
            )
            _LAST_RANKING_OUTCOME = ("operational_error", f"empty_reply:{finish_reason}")
            return []

        verdict = _parse_verdict(content, len(items))
        if verdict is None:
            logger.warning(
                "Unusable ranking verdict (finish_reason=%s, %d chars) — "
                "failing closed (operational error). Reply began: %r",
                finish_reason,
                len(content),
                content[:120],
            )
            _LAST_RANKING_OUTCOME = ("operational_error", f"malformed_verdict:{finish_reason}")
            return []

        kept, notes, rejected = verdict
        for i, why in rejected:
            logger.info(
                "Rejected: %s — %s", items[i].get("title", "")[:70], why or "no reason given"
            )
        logger.info("Model kept %d of %d candidates", len(kept), len(items))
        if kept:
            _LAST_RANKING_OUTCOME = ("selected", f"kept={len(kept)}")
        else:
            _LAST_RANKING_OUTCOME = ("abstained", "model_rejected_all_candidates")
        ranked = [
            {**items[i], "headline_note": notes[i]} if i in notes else items[i]
            for i in kept
        ]
        launches = _launch_names(content)
        # Today's verdict replaces the name a held launch was stored with.
        ranked = [
            {**{key: value for key, value in item.items() if key != "launch"},
             **({"launch": launches[i]} if i in launches else {})}
            for i, item in zip(kept, ranked)
        ]
        # The verdict explains only its first choice. Keep that with the item,
        # so the digest record can say why it was picked.
        reason = " ".join((_verdict_object(content) or {}).get("reason", "").split())
        if ranked and reason:
            ranked[0] = {**ranked[0], "pick_reason": reason}
        return ranked
    except Exception as e:
        logger.error("Failed to rank items with AI (%s) — failing closed", type(e).__name__)
        _LAST_RANKING_OUTCOME = ("operational_error", f"exception:{type(e).__name__}")

    # Fail closed: never ship an arbitrary date-ordered item when ranking cannot be established.
    return []
