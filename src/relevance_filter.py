"""Deterministic relevance filtering, canonicalization, deduplication, and quality gating.

Centralizes URL normalization, UTC date normalization, word-boundary keyword matching,
context-aware exclusions, same-event deduplication, and fail-closed quality/grounding gates.
"""

from datetime import datetime, timezone
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from src.constants import (
    BODY_EXCLUDE_PATTERNS,
    CASE_SENSITIVE_ACRONYMS,
    DEDUP_SIMILARITY_THRESHOLD,
    MIN_GROUNDING_CHARS,
    MIN_QUALITY_SCORE,
    SOURCE_TIER_WEIGHTS,
    TITLE_EXCLUDE_PATTERNS,
)

# Tracking query params stripped during URL canonicalization
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAM_NAMES = {
    "ref",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "s",
    "si",
}

# Compiled exclusion regexes
_TITLE_EXCLUDE_RES = [re.compile(p, re.IGNORECASE) for p in TITLE_EXCLUDE_PATTERNS]
_BODY_EXCLUDE_RES = [re.compile(p, re.IGNORECASE) for p in BODY_EXCLUDE_PATTERNS]

# Patterns that indicate metadata-only or non-substantive summaries (ungroundable)
_HN_METADATA_ONLY_RE = re.compile(
    r"^\s*\d+\s+points?\s*[·•\-|]\s*\d+\s+comments?\s*$",
    re.IGNORECASE,
)
_IMAGE_ALT_ONLY_RE = re.compile(
    r"^\s*(?:a\s+web\s+next\s+to\s+a\s+laptop|black\s+screen\s+with\s+illustrations|an?\s+illustration\s+of\b|image\s+showing\b)",
    re.IGNORECASE,
)

# Technical engineering signal terms for deterministic scoring
_TECHNICAL_SIGNAL_RE = re.compile(
    r"\b(?:api|sdk|benchmark|eval(?:s|uation)?|latency|throughput|context\s+window|quantiz\w*|"
    r"fp4|fp8|mxfp8|nvfp4|lora|qlora|vllm|sglang|pytorch|cuda|tpu|gpu|websocket\w*|mcp|"
    r"sandbox\w*|harness|postmortem|regression|system\s+card|distributed\s+training|"
    r"sequence[- ]parallel|verifiable|open[- ]weights|inference|tool\s+(?:use|calling|testing)|"
    r"function\s+calling|token\w*|embedding\w*|reranker|commits?|contributors?|breaking\s+change)\b",
    re.IGNORECASE,
)

# Routine vendor tutorial / marketing framing penalty patterns
_VENDOR_TUTORIAL_RE = re.compile(
    r"\b(?:with\s+amazon\s+(?:bedrock|nova|sagemaker|quick|neptune)|"
    r"on\s+amazon\s+(?:bedrock|sagemaker)|"
    r"build\s+\w+\s+with\s+sagemaker|"
    r"comprehensive\s+guide\s+to\s+migrating|"
    r"conversational\s+podcasts\s+with\s+amazon|"
    r"omnichannel\s+ordering\s+with\s+amazon|"
    r"workforce\s+ai\s+agents\s+with)\b",
    re.IGNORECASE,
)

# Stopwords for title/event similarity clustering
_STOPWORDS = {
    "a", "an", "the", "and", "or", "for", "to", "of", "in", "on", "with", "at",
    "by", "from", "as", "is", "are", "now", "new", "introducing", "announcing",
    "launching", "launch", "releases", "release", "released", "our", "your",
    "how", "why", "what", "that", "this", "into", "using", "via", "we", "were",
    "we're", "two", "more", "most", "show", "hn", "tell", "ask",
}

# Known entity/version tokens that strongly identify an event cluster
_ENTITY_VERSION_RE = re.compile(
    r"\b(?:gpt-\d+(?:\.\d+)*|claude\s+\d+(?:\.\d+)*|gemini\s+\d+(?:\.\d+)*|"
    r"gemma\s+\d+(?:\.\d+)*|deepseek-v\d+(?:\.\d+)*|llama\s+\d+(?:\.\d+)*|"
    r"mistral\s+\w+\s+\d+(?:\.\d+)*|nemotron\s+\d+|vllm\s+v?\d+\.\d+|"
    r"eighth[- ]generation\s+tpus?|tpus?\s+for\s+the\s+agentic\s+era|"
    r"workspace\s+agents?\s+in\s+chatgpt)\b",
    re.IGNORECASE,
)

# Model/product family + version extractor to strictly forbid merging conflicting versions
_MODEL_VERSION_FAMILY_RE = re.compile(
    r"\b(gpt|claude|gemini|gemma|deepseek|llama|mistral|nemotron|qwen|vllm|sglang|ollama|"
    r"transformers|openai-python|anthropic-sdk-python|playwright-python|unsloth|langchain-core)"
    r"[\s\-_]+(?:(?:medium|pro|flash|sonnet|opus|haiku|nano|mini|omni|v)\s*)*v?(\d+(?:\.\d+)*)\b",
    re.IGNORECASE,
)


def _extract_model_versions(text: str) -> dict[str, set[str]]:
    """Extract {family: {version_strings}} so conflicting versions (e.g. GPT-5.4 vs GPT-5.5) never merge."""
    versions: dict[str, set[str]] = {}
    for family, ver in _MODEL_VERSION_FAMILY_RE.findall(text or ""):
        fam = family.lower()
        versions.setdefault(fam, set()).add(ver.lower())
    return versions


def _has_conflicting_model_versions(title_a: str, title_b: str) -> bool:
    """Return True if two headlines reference the same model/product family with conflicting versions."""
    va = _extract_model_versions(title_a)
    vb = _extract_model_versions(title_b)
    for fam in set(va) & set(vb):
        if va[fam] != vb[fam] and not (va[fam] & vb[fam]):
            return True
    return False

# Cache compiled keyword regexes for speed
_KW_REGEX_CACHE: dict[tuple[str, bool], re.Pattern] = {}


def canonicalize_url(url: str) -> str:
    """Normalize a URL for reliable cross-source deduplication.

    - Lowercases scheme and hostname
    - Strips leading 'www.'
    - Removes tracking query params (utm_*, ref, fbclid, etc.) and fragments
    - Preserves meaningful query params (e.g. HN ?id=12345), sorted deterministically
    - Strips trailing slashes on non-root paths
    """
    if not url or not isinstance(url, str):
        return ""

    raw = url.strip()
    if not raw:
        return ""

    try:
        parsed = urlparse(raw)
    except Exception:
        return raw.lower().rstrip("/")

    if not parsed.scheme or not parsed.netloc:
        return raw.lower().rstrip("/")

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    # Strip default ports
    if scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    elif scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]

    path = parsed.path or ""
    path = re.sub(r"/+", "/", path)
    if path.endswith("/") and len(path) > 1:
        path = path.rstrip("/")
    elif path == "/":
        path = ""

    # Filter out tracking query params while preserving meaningful ones
    kept_params = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl in _TRACKING_PARAM_NAMES or any(kl.startswith(p) for p in _TRACKING_PARAM_PREFIXES):
            continue
        kept_params.append((k, v))
    kept_params.sort()
    query = urlencode(kept_params)

    return urlunparse((scheme, netloc, path, "", query, ""))


def normalize_published_utc(published: str) -> str:
    """Normalize any ISO-8601 date/datetime string to canonical UTC ISO-8601."""
    if not published or not isinstance(published, str):
        return ""

    raw = published.strip()
    if not raw:
        return ""

    try:
        candidate = raw.replace("Z", "+00:00")
        if len(candidate) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
            dt = datetime.fromisoformat(candidate).replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    except (ValueError, TypeError):
        return raw


def _compile_keyword_regex(keyword: str) -> re.Pattern:
    """Compile a word-boundary regex for a keyword (case-sensitive for collision-prone acronyms)."""
    case_sensitive = keyword in CASE_SENSITIVE_ACRONYMS
    cache_key = (keyword, case_sensitive)
    compiled = _KW_REGEX_CACHE.get(cache_key)
    if compiled is not None:
        return compiled

    escaped = re.escape(keyword.strip())
    # Allow flexible whitespace/hyphens inside multi-word phrases
    escaped = escaped.replace(r"\ ", r"[\s\-]+")
    pattern = rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"
    flags = 0 if case_sensitive else re.IGNORECASE
    compiled = re.compile(pattern, flags)
    _KW_REGEX_CACHE[cache_key] = compiled
    return compiled


def matches_keyword(text: str, keyword: str) -> bool:
    """Return True if keyword matches text on word boundaries (case-sensitive for key acronyms)."""
    if not text or not keyword or not keyword.strip():
        return False
    return _compile_keyword_regex(keyword).search(text) is not None


def matches_any_keyword(text: str, keywords: list[str]) -> list[str]:
    """Return all matching keywords in text using word-boundary matching."""
    if not text or not keywords:
        return []
    return [kw for kw in keywords if matches_keyword(text, kw)]


def is_excluded(item: dict) -> tuple[bool, str | None]:
    """Check whether an item should be excluded as PR, policy, consumer fluff, M&A, or rant.

    Applies broader patterns to titles and stricter patterns to body text so technical
    changelogs mentioning e.g. 'scheduling policy' are not falsely excluded.
    """
    title = item.get("title", "") or ""
    body = item.get("raw_summary") or item.get("summary") or ""

    for regex in _TITLE_EXCLUDE_RES:
        if regex.search(title):
            return True, f"title:{regex.pattern}"

    for regex in _BODY_EXCLUDE_RES:
        if regex.search(body):
            return True, f"body:{regex.pattern}"

    return False, None


def has_groundable_content(item: dict, min_chars: int = MIN_GROUNDING_CHARS) -> tuple[bool, str]:
    """Check whether an item has enough verifiable source content to support grounded synthesis.

    Fails closed on empty summaries, Hacker News score-only strings ('184 points · 78 comments'),
    and image-alt-only snippets ('A web next to a laptop').
    """
    raw = (item.get("raw_summary") if item.get("raw_summary") is not None else item.get("summary", "")) or ""
    cleaned = " ".join(str(raw).split()).strip()

    if not cleaned:
        return False, "empty_source_content"

    if _HN_METADATA_ONLY_RE.match(cleaned):
        return False, "metadata_only_hn_summary"

    if _IMAGE_ALT_ONLY_RE.match(cleaned) and len(cleaned) < 120:
        return False, "image_alt_text_only"

    if len(cleaned) < min_chars:
        return False, f"too_short:{len(cleaned)}<{min_chars}"

    return True, "ok"


def is_relevant_item(
    item: dict,
    filter_keywords: list[str] | None = None,
    topics: list[dict] | None = None,
) -> tuple[bool, str | None, str]:
    """Unified deterministic relevance filter with word-boundary matching and exclusions.

    Returns:
        (is_relevant, matched_topic_id, reason)
    """
    excluded, excl_reason = is_excluded(item)
    if excluded:
        return False, None, f"excluded:{excl_reason}"

    title = item.get("title", "") or ""
    body = item.get("raw_summary") or item.get("summary") or ""
    text = f"{title} {body}".strip()

    if filter_keywords:
        matched_kws = matches_any_keyword(text, filter_keywords)
        if not matched_kws:
            return False, None, "no_keyword_match"
    else:
        matched_kws = []

    topic_id = item.get("topic_id")
    if not topic_id and topics:
        # Pick topic with the most specific/highest-count matches (preferring title matches)
        best_topic = None
        best_score = (0, 0)
        for topic in topics:
            t_kws = topic.get("keywords", [])
            title_hits = len(matches_any_keyword(title, t_kws))
            total_hits = len(matches_any_keyword(text, t_kws))
            if total_hits > 0:
                candidate_score = (title_hits, total_hits)
                if candidate_score > best_score:
                    best_score = candidate_score
                    best_topic = topic["id"]
        topic_id = best_topic

    return True, topic_id, "matched"


def _source_priority(item: dict) -> tuple[float, int]:
    """Ranking key for choosing the canonical representative when merging duplicate items."""
    source = item.get("source", "")
    tier = SOURCE_TIER_WEIGHTS.get(source, 0.4)
    raw = (item.get("raw_summary") if item.get("raw_summary") is not None else item.get("summary", "")) or ""
    groundable, _ = has_groundable_content(item)
    content_score = len(raw) if groundable else 0
    return (tier, content_score)


def _title_tokens(title: str) -> set[str]:
    """Extract normalized meaningful tokens from a title for event clustering."""
    tokens = re.findall(r"[a-z0-9]+(?:[\.\-][a-z0-9]+)*", (title or "").lower())
    return {t for t in tokens if len(t) >= 2 and t not in _STOPWORDS}


def _extract_event_keys(item: dict) -> set[str]:
    """Extract canonical entity/version keys (e.g. 'gpt-5.5', 'workspace agents in chatgpt')."""
    text = item.get("title", "") or ""
    keys = set()
    for match in _ENTITY_VERSION_RE.findall(text):
        normalized = " ".join(match.lower().split())
        # Collapse plural/tpu wording variants
        if "tpu" in normalized and ("eighth" in normalized or "agentic era" in normalized):
            normalized = "google-8th-gen-tpu"
        elif "workspace agent" in normalized:
            normalized = "openai-workspace-agents"
        keys.add(normalized)
    return keys


# Tokens signaling a distinct downstream engineering event (not the initial launch/release)
_DISTINCT_EVENT_RE = re.compile(
    r"\b(?:postmortem|regression|outage|incident|vulnerability|vulnerabilities|exploit|"
    r"jailbreak|benchmark\w*|eval(?:s|uation)?|latency|pricing|fine[- ]?tun\w*|"
    r"quantiz\w*|migrat\w*|tutorial|guide|review|comparison|vs\.?|bug|crash|refusal\w*|"
    r"deprecation|security|breach|audit|critique|cancelled)\b",
    re.IGNORECASE,
)

# Tokens signaling a primary model/product launch or companion release artifact
_LAUNCH_ARTIFACT_RE = re.compile(
    r"\b(?:introducing|announcing|launching|releases?|released|system\s+card|"
    r"in\s+the\s+api|available|now\s+available|for\s+the\s+agentic\s+era)\b",
    re.IGNORECASE,
)


def _is_same_event(item_a: dict, item_b: dict, similarity_threshold: float) -> bool:
    """Detect whether two items with different URLs cover the same underlying development.

    Requires event evidence beyond a shared model/version identifier so distinct events
    about the same model (e.g. a launch vs a later latency regression postmortem) are not collapsed.
    """
    title_a = item_a.get("title", "") or ""
    title_b = item_b.get("title", "") or ""

    # Hard guard: NEVER merge conflicting model/product version identities (e.g. GPT-5.4 vs GPT-5.5)
    # regardless of how similar the surrounding headline text is.
    if _has_conflicting_model_versions(title_a, title_b):
        return False

    tokens_a = _title_tokens(title_a)
    tokens_b = _title_tokens(title_b)

    union = len(tokens_a | tokens_b)
    intersection = len(tokens_a & tokens_b)
    jaccard = (intersection / union) if union else 0.0

    # Shared entity/version key only merges when both headlines describe the same launch/release
    # cluster (or have strong title overlap), never when one signals a distinct downstream event.
    keys_a = _extract_event_keys(item_a)
    keys_b = _extract_event_keys(item_b)
    if keys_a and keys_b and (keys_a & keys_b):
        distinct_a = set(m.lower() for m in _DISTINCT_EVENT_RE.findall(title_a))
        distinct_b = set(m.lower() for m in _DISTINCT_EVENT_RE.findall(title_b))
        if distinct_a != distinct_b:
            # One headline is a distinct event (e.g. postmortem/regression) not shared by the other
            return jaccard >= max(0.65, similarity_threshold)
        if not distinct_a:
            # Neither is a distinct downstream event: require launch/artifact evidence or bare model headline
            launch_or_bare_a = bool(_LAUNCH_ARTIFACT_RE.search(title_a)) or len(tokens_a) <= 3
            launch_or_bare_b = bool(_LAUNCH_ARTIFACT_RE.search(title_b)) or len(tokens_b) <= 3
            if launch_or_bare_a and launch_or_bare_b:
                return True
        if jaccard >= 0.5:
            return True

    if len(tokens_a) < 3 or len(tokens_b) < 3:
        return False

    # Also catch subset headlines (e.g., "Workspace Agents in ChatGPT" vs "Introducing workspace agents in ChatGPT")
    overlap_min = intersection / min(len(tokens_a), len(tokens_b))
    return jaccard >= similarity_threshold or (overlap_min >= 0.8 and intersection >= 3)


def _merge_duplicate_items(primary: dict, secondary: dict) -> dict:
    """Merge a duplicate item into the higher-priority primary item, preserving accurate provenance."""
    merged = primary.copy()
    related = list(merged.get("related_urls") or [])
    sec_url = secondary.get("url", "")
    prim_canon = canonicalize_url(merged.get("url", ""))
    if sec_url and canonicalize_url(sec_url) != prim_canon and sec_url not in related:
        related.append(sec_url)
    for extra in secondary.get("related_urls") or []:
        if extra and extra not in related and canonicalize_url(extra) != prim_canon:
            related.append(extra)
    if related:
        merged["related_urls"] = related

    # Track all merged source attributions explicitly
    provenance = dict(merged.get("provenance") or {
        "source": merged.get("source", "Unknown"),
        "url": merged.get("url", ""),
        "canonical_url": prim_canon,
    })
    merged_sources = list(provenance.get("merged_sources") or [])
    sec_source = secondary.get("source", "")
    if sec_source and sec_source != merged.get("source") and sec_source not in merged_sources:
        merged_sources.append(sec_source)
    if merged_sources:
        provenance["merged_sources"] = merged_sources

    # Preserve HN engagement signal if secondary came from Hacker News
    if secondary.get("source") == "Hacker News" and secondary.get("score"):
        merged["hn_score"] = max(merged.get("hn_score", 0), secondary.get("score", 0))

    # If primary has empty summary but secondary has real content, carry excerpt with explicit attribution
    prim_ok, _ = has_groundable_content(merged)
    sec_ok, _ = has_groundable_content(secondary)
    if not prim_ok and sec_ok:
        sec_raw = secondary.get("raw_summary") or secondary.get("summary", "")
        merged["raw_summary"] = sec_raw
        merged["summary"] = sec_raw
        merged["excerpt_source"] = secondary.get("source", "Unknown")
        merged["excerpt_url"] = secondary.get("url", "")
        provenance["excerpt_source"] = secondary.get("source", "Unknown")
        provenance["excerpt_url"] = secondary.get("url", "")
        provenance["content_chars"] = len(sec_raw)

    merged["provenance"] = provenance
    return merged


def deduplicate_items(
    items: list[dict],
    similarity_threshold: float = DEDUP_SIMILARITY_THRESHOLD,
    cluster_events: bool = True,
) -> list[dict]:
    """Deduplicate items by canonical URL and (optionally) same-event clustering.

    Prefers the higher-credibility / richer-content primary source when merging duplicates.
    """
    if not items:
        return []

    # Step 1: Canonical URL deduplication
    by_url: dict[str, int] = {}
    url_unique: list[dict] = []

    for item in items:
        url = item.get("url", "")
        canon = canonicalize_url(url)
        if canon and canon in by_url:
            idx = by_url[canon]
            existing = url_unique[idx]
            if _source_priority(item) > _source_priority(existing):
                url_unique[idx] = _merge_duplicate_items(item, existing)
            else:
                url_unique[idx] = _merge_duplicate_items(existing, item)
            continue

        item_copy = item.copy()
        if canon:
            item_copy["canonical_url"] = canon
            by_url[canon] = len(url_unique)
        url_unique.append(item_copy)

    if not cluster_events:
        return url_unique

    # Step 2: Same-event clustering across different URLs
    clustered: list[dict] = []
    for item in url_unique:
        matched_idx = None
        for idx, existing in enumerate(clustered):
            if _is_same_event(existing, item, similarity_threshold):
                matched_idx = idx
                break

        if matched_idx is not None:
            existing = clustered[matched_idx]
            if _source_priority(item) > _source_priority(existing):
                clustered[matched_idx] = _merge_duplicate_items(item, existing)
            else:
                clustered[matched_idx] = _merge_duplicate_items(existing, item)
        else:
            clustered.append(item)

    return clustered


def score_item_deterministic(
    item: dict,
    feedback_weights: dict[str, float] | None = None,
    require_grounding: bool = True,
    min_grounding_chars: int = MIN_GROUNDING_CHARS,
) -> dict:
    """Compute a deterministic quality score (0-10) and fail-closed gate verdict.

    Used both for pre-LLM gating and deterministic fallback when the LLM ranker fails.
    Fallback scoring MUST NOT bypass quality or grounding gates.
    """
    reasons: list[str] = []

    excluded, excl_reason = is_excluded(item)
    if excluded:
        return {
            "score": 0.0,
            "passes_quality_gate": False,
            "reasons": [f"excluded:{excl_reason}"],
        }

    groundable, ground_reason = has_groundable_content(item, min_chars=min_grounding_chars)
    if require_grounding and not groundable:
        return {
            "score": 0.0,
            "passes_quality_gate": False,
            "reasons": [f"ungroundable:{ground_reason}"],
        }

    title = item.get("title", "") or ""
    raw = (item.get("raw_summary") if item.get("raw_summary") is not None else item.get("summary", "")) or ""
    text = f"{title} {raw}"
    source = item.get("source", "Unknown")

    # 1. Source credibility base (0.0 - 4.0)
    tier = SOURCE_TIER_WEIGHTS.get(source, 0.45)
    score = tier * 4.0
    reasons.append(f"source_tier:{tier:.2f}")

    # 2. Technical engineering specificity (0.0 - 3.5)
    tech_hits = set(m.lower() for m in _TECHNICAL_SIGNAL_RE.findall(text))
    tech_points = min(3.5, len(tech_hits) * 0.85)
    score += tech_points
    if tech_hits:
        reasons.append(f"tech_signals:{len(tech_hits)}")

    # 3. Content richness (0.0 - 1.5)
    if groundable:
        if len(raw) >= 200:
            score += 1.5
        elif len(raw) >= 80:
            score += 1.0
        else:
            score += 0.5

    # 4. Community / multi-source corroboration bonus (0.0 - 1.0)
    corroboration = 0.0
    if item.get("related_urls"):
        corroboration += 0.6
        reasons.append("multi_source_corroborated")
    hn_score = item.get("hn_score") or item.get("score") or 0
    if hn_score >= 300:
        corroboration += 0.4
    elif hn_score >= 150:
        corroboration += 0.2
    upvotes = item.get("upvotes") or 0
    if upvotes >= 30:
        corroboration += 0.4
    score += min(1.0, corroboration)

    # 5. Penalties for routine vendor tutorials or minor UI-only tweaks
    if _VENDOR_TUTORIAL_RE.search(text):
        score -= 1.8
        reasons.append("vendor_tutorial_penalty")

    # Mild GitHub release signal refinement (never categorically rejects beta/patch with real fixes)
    if item.get("type") == "release":
        if re.search(r"\b(?:ui/ux|sidebar|deleting chats|redesigned ui)\b", text, re.IGNORECASE) and not re.search(
            r"\b(?:kernel|cuda|quantiz|throughput|latency|memory|breaking|security|fix\w*\s+crash)\b",
            text,
            re.IGNORECASE,
        ):
            score -= 2.5
            reasons.append("minor_ui_release_penalty")

    # Apply clamped user feedback weight only as a bounded adjustment (cannot rescue score < gate)
    topic_id = item.get("topic_id", "")
    if feedback_weights and topic_id in feedback_weights:
        weight = max(0.75, min(1.25, float(feedback_weights[topic_id])))
        # Only adjust items that already have baseline signal
        if score >= MIN_QUALITY_SCORE:
            score *= weight
            reasons.append(f"feedback_weight:{weight:.2f}")

    score = round(max(0.0, min(10.0, score)), 2)
    passes = score >= MIN_QUALITY_SCORE and (groundable or not require_grounding)
    return {
        "score": score,
        "passes_quality_gate": passes,
        "reasons": reasons,
    }
