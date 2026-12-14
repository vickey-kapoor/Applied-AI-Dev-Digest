"""Deterministic source-evidence grounding verification and URL canonicalization.

Ported and hardened from Phase A (PR #83) onto main. Distinguishes deterministic
artifact checks (URLs, complete CLI/install commands + extras + shell chains,
numeric & prose quantitative claims, metric + direction polarity binding, and
strict schema validation) from semantic factuality verification.

All verification reports explicitly label scope as ``deterministic_artifacts_only``
and fail closed whenever required evidence is missing or contradicted.
"""

from __future__ import annotations

import re
import shlex
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Tracking parameters stripped during URL canonicalization
_TRACKING_PARAMS = frozenset({
    "ref",
    "source",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "s",
    "si",
})

# Regexes for deterministic post-verification of URLs, complete commands, and quantitative claims
_URL_RE = re.compile(r"https?://[^\s\)\],;\"'<>`]+", re.IGNORECASE)
_COMMAND_START_RE = re.compile(
    r"\b(?:(?:pip3?|uv\s+pip|uv|npm|pnpm|yarn|cargo|brew|conda|apt(?:-get)?)\s+"
    r"(?:install|add|uninstall|run|exec)|"
    r"docker\s+(?:pull|run|build|compose)|"
    r"git\s+(?:clone|checkout|pull|fetch)|"
    r"ollama\s+(?:run|pull|serve)|"
    r"(?:vllm|sglang)\s+(?:serve|bench)|"
    r"huggingface-cli\s+[a-z0-9_-]+|"
    r"npx|pytest|uvicorn|curl|wget)\b",
    re.IGNORECASE,
)
# Unquoted script/interpreter invocations (e.g. `python invented_script.py`, `python3 -m pkg`, `bash setup.sh`, `./run.sh`)
# Deliberately requires a script filename, -m/-c flag, or ./ path so prose like "Python 3.11" is not matched.
_SCRIPT_EXEC_RE = re.compile(
    r"(?:"
    r"\b(?:python3?|bash|sh|node)\s+(?:-[mc]\s+(?:[\"'][^\"']+[\"']|\S+)|[\"']?(?:\./|/)?[\w./-]+\.(?:py|sh|js|mjs|ts|cjs)[\"']?)|"
    r"(?<![A-Za-z0-9_./])(\./[A-Za-z0-9_./-]+\.(?:sh|py|js|rb|pl|bin|out)|"
    r"\./[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)"
    r")",
    re.IGNORECASE,
)
_BACKTICK_CODE_RE = re.compile(r"`([^`\r\n]{3,200})`")
_SHELL_CHAIN_RE = re.compile(r"(?:&&|\|\||;|\|)")
_SUSPICIOUS_BACKTICK_CLI_RE = re.compile(
    r"(?:\b(?:pip3?|uv|npm|pnpm|yarn|cargo|brew|conda|apt(?:-get)?|docker|git|curl|wget|bash|sh|python3?|pytest|uvicorn|node|npx|ollama|vllm|sglang)\b|"
    r"(?:&&|\|\||;|\|))",
    re.IGNORECASE,
)

# Prose words that terminate an inline unquoted CLI command in natural-language sentences
_PROSE_TERMINATORS = frozenset({
    "and", "or", "to", "for", "via", "then", "from", "see", "check", "visit",
    "use", "using", "in", "on", "at", "if", "when", "which", "that", "with",
    "before", "after", "as", "by", "the", "a", "an", "is", "are", "was",
    "available", "docs", "documentation", "details", "instructions", "start",
    "try", "test", "install", "run", "running", "upgrade", "read", "explore",
})

# Quantitative claims, technical specs, and benchmark numbers requiring source evidence
_QUANT_SPEC_PATTERNS = [
    ("percent", re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:%|percent\b|per\s+cent\b|pct\b)", re.IGNORECASE)),
    (
        "multiplier",
        re.compile(
            r"\b(\d+(?:\.\d+)?)\s*(?:x\b|-?fold\b|\s+times\s+(?:faster|slower|higher|lower|more|less|larger|smaller|cheaper)\b)",
            re.IGNORECASE,
        ),
    ),
    ("currency", re.compile(r"\$(\d+(?:,\d{3})*(?:\.\d+)?\s*[kmb]?)\b", re.IGNORECASE)),
    (
        "tech_spec",
        re.compile(
            r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*"
            r"(k|m|b|t|ms|gb|tb|mb|kb|tok/s|tokens?|params?|parameters?|"
            r"commits?|contributors?|gpus?|tpus?|h100s?|b200s?|million|billion)\b",
            re.IGNORECASE,
        ),
    ),
    ("version", re.compile(r"\b(v\d+\.\d+(?:\.\d+)?(?:-[a-z0-9.]+)?)\b", re.IGNORECASE)),
]

# Prose-word quantitative claims (e.g. "nine hundred percent", "tenfold", "triple")
_PROSE_NUM_WORD_RE = re.compile(
    r"\b((?:(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)[\s\-]+)+)"
    r"(percent|per\s+cent|times\s+(?:faster|slower|higher|lower|more|less))\b",
    re.IGNORECASE,
)
_PROSE_MULTIPLIER_RE = re.compile(
    r"\b(twofold|threefold|fourfold|fivefold|sixfold|sevenfold|eightfold|ninefold|tenfold|"
    r"double|doubled|triple|tripled|quadruple|quadrupled)\b",
    re.IGNORECASE,
)

# Benchmark names for unitless & percentage benchmark score extraction and binding
_BENCHMARK_NAME_PAT = (
    r"swe-bench(?:\s+(?:verified|lite|full))?|"
    r"mmlu(?:-pro)?|"
    r"gpqa(?:\s+diamond)?|"
    r"humaneval\+?|"
    r"mbpp\+?|"
    r"gsm8k|"
    r"math(?:-500)?|"
    r"aime(?:\s+20\d{2})?|"
    r"livecodebench|"
    r"osworld|"
    r"webarena|"
    r"terminal-bench|"
    r"tau-bench|"
    r"gaia|"
    r"bfcl|"
    r"big-bench(?:\s+hard)?|"
    r"bbh|"
    r"arc(?:-agi(?:-2)?|-c|-e)|"
    r"hellaswag|"
    r"winogrande|"
    r"truthfulqa|"
    r"ifeval|"
    r"mt-bench|"
    r"arena-hard|"
    r"chatbot\s+arena|"
    r"lmarena|"
    r"beir|"
    r"mteb|"
    r"bleu|"
    r"rouge(?:-[12l])?|"
    r"ndcg(?:@\d+)?|"
    r"pass@\d+|"
    r"f1(?:\s+score)?|"
    r"elo|"
    r"perplexity|"
    r"wer|"
    r"cer|"
    r"fid|"
    r"auroc"
)
_BENCHMARK_NAME_RE = re.compile(rf"\b({_BENCHMARK_NAME_PAT})\b", re.IGNORECASE)
_SCORE_BEFORE_BENCH_RE = re.compile(
    rf"\b(?:scores?|scored|scoring|achiev\w*|reach\w*|hit\w*|obtains?|gets?|got|of|at)?\s*"
    rf"(\d+(?:\.\d+)?)\s*(?:%|percent\b|points?\b|pts?\b)?\s+"
    rf"(?:on|in|for|across)\s+(?:the\s+)?({_BENCHMARK_NAME_PAT})\b",
    re.IGNORECASE,
)
_BENCH_BEFORE_SCORE_RE = re.compile(
    rf"\b({_BENCHMARK_NAME_PAT})\b(?:\s+(?:score|benchmark|eval(?:uation)?|result|rating|accuracy))?"
    rf"(?:\s*(?:[:=]|—|-)\s*|\s+(?:of|at|is|was|reached|achieved|scored|scores|hits?|to)\s+|\s+)"
    rf"(\d+(?:\.\d+)?)(?:\s*(?:%|percent\b|points?\b|pts?\b))?",
    re.IGNORECASE,
)
_GENERIC_SCORE_PHRASE_RE = re.compile(
    r"\b(?:scores?|scored|scoring|score\s+of|rating\s+of|elo\s+of)\s+(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)

# Conservative metric & direction buckets to bind numbers to their claimed metric and polarity
_METRIC_BUCKETS: dict[str, re.Pattern] = {
    "throughput": re.compile(r"\b(?:throughput|tok/s|tokens?/sec|qps|rps|speedup|faster)\b", re.IGNORECASE),
    "latency": re.compile(r"\b(?:latency|ttft|prefill|decode|p99|p95|cold\s+start|response\s+time|\d+ms)\b", re.IGNORECASE),
    "cost": re.compile(r"\b(?:cost|price|pricing|cheaper|spend|savings)\b", re.IGNORECASE),
    "memory": re.compile(r"\b(?:memory|vram|ram|kv[- ]cache|footprint)\b", re.IGNORECASE),
    "accuracy_eval": re.compile(r"\b(?:accuracy|ndcg|pass@\d+|swe-bench|beir|benchmark|eval|mmlu|f1)\b", re.IGNORECASE),
    "error_regression": re.compile(r"\b(?:error|errors|regression|failure|refusal|drift)\b", re.IGNORECASE),
}
_DIRECTION_INCREASE_RE = re.compile(
    r"\b(?:improv\w*|increas\w*|gain\w*|boost\w*|higher|faster|more|speedup|grew|larger|up\s+by|spike)\b",
    re.IGNORECASE,
)
_DIRECTION_DECREASE_RE = re.compile(
    r"\b(?:reduc\w*|cut\w*|decreas\w*|lower\w*|slower|less|drop\w*|smaller|cheaper|down\s+by|sav\w*)\b",
    re.IGNORECASE,
)

# Placeholders and metadata-only HN blurbs that represent absent source content
_EMPTY_PLACEHOLDERS = frozenset({
    "n/a",
    "none",
    "no description",
    "no summary available",
    "coming soon",
    "tbd",
})
_METADATA_ONLY_SUMMARY_RE = re.compile(
    r"^\s*\d+\s+points?\s*[·•\-|,]?\s*\d+\s+comments?\s*$",
    re.IGNORECASE,
)

MIN_GROUNDABLE_CHARS = 40


def canonicalize_url(url: str) -> str:
    """Normalize a URL for reliable deduplication and URL provenance matching.

    - Lowercases scheme and hostname
    - Strips leading 'www.'
    - Removes tracking query params (utm_*, ref, fbclid, etc.) and fragments
    - Preserves meaningful query params, sorted deterministically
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
        return raw.lower()

    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return raw.lower()

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    path = parsed.path or ""
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    kept_params = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    )
    query = urlencode(kept_params)

    return urlunparse((scheme, netloc, path, "", query, ""))


def has_groundable_content(item: dict) -> tuple[bool, str]:
    """Check whether an item carries sufficient source evidence for grounded synthesis."""
    if not isinstance(item, dict):
        return False, "invalid_item"

    url = (item.get("url") or "").strip()
    try:
        parsed = urlparse(url)
    except Exception:
        parsed = None
    if not parsed or parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False, "missing_valid_url"

    article = (item.get("article_text") or "").strip()
    raw_summary = (
        item.get("raw_summary")
        if item.get("raw_summary") is not None
        else item.get("summary", "")
    )
    raw_summary = (raw_summary or "").strip()
    title = (item.get("title") or "").strip()

    body = article or raw_summary
    if not body:
        return False, "empty_source_text"

    body_norm = " ".join(body.lower().split())
    if body_norm in _EMPTY_PLACEHOLDERS:
        return False, "placeholder_source_text"
    if _METADATA_ONLY_SUMMARY_RE.match(body_norm):
        return False, "metadata_only_summary"

    if len(body) < MIN_GROUNDABLE_CHARS:
        return False, "insufficient_source_length"

    return True, "ok"


def _normalize_number(raw: str) -> str:
    cleaned = raw.replace(",", "").strip().lower()
    if "." in cleaned:
        cleaned = cleaned.rstrip("0").rstrip(".")
    return cleaned


def _split_sentences(text: str) -> list[str]:
    if not text:
        return []
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip() for p in parts if p and p.strip()]


def _extract_metrics_and_direction(clause: str) -> tuple[set[str], set[str]]:
    metrics = {name for name, pat in _METRIC_BUCKETS.items() if pat.search(clause)}
    directions: set[str] = set()
    if _DIRECTION_INCREASE_RE.search(clause):
        directions.add("increase")
    if _DIRECTION_DECREASE_RE.search(clause):
        directions.add("decrease")
    return metrics, directions


def _extract_urls(text: str) -> list[str]:
    """Extract URLs from text, stripping trailing sentence punctuation."""
    urls = []
    for match in _URL_RE.findall(text or ""):
        cleaned = match.rstrip(".,;:!?)")
        if cleaned:
            urls.append(cleaned)
    return urls


def _tokenize_command_conservative(cmd: str) -> tuple[str, ...] | None:
    """Parse a command string into canonical lowercase tokens via shlex, or None if unparseable."""
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    return tuple(t.lower() for t in tokens)


def _scan_quoted_aware_args(line_segment: str, prefix: str) -> tuple[list[str], bool]:
    """Conservatively scan CLI arguments preserving quoted tokens (e.g. `pip install "pkg"`).

    Returns ``(tokens, unparseable)``. When ``unparseable`` is True (e.g. an unclosed
    quote after a command prefix), callers fail closed by emitting the raw command text.
    """
    is_git_clone = prefix.lower() == "git clone"
    s = line_segment.lstrip()
    if not s:
        return [], False

    tokens: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break

        ch = s[i]
        # Quoted argument token (e.g. "invented-package" or 'vllm>=0.20')
        if ch in ('"', "'"):
            quote = ch
            j = i + 1
            while j < n and s[j] != quote:
                if s[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            if j >= n:
                # Unclosed quote -> fail closed as unparseable command-like text
                return tokens, True
            inner = s[i + 1 : j].strip()
            i = j + 1
            ended_sentence = i < n and s[i] in (".", ",", ":")
            if inner:
                tokens.append(inner)
            if ended_sentence:
                break
            continue

        # Unquoted token up to whitespace
        j = i
        while j < n and not s[j].isspace():
            j += 1
        raw_tok = s[i:j]
        i = j

        # If a quote starts mid-token (e.g. --extra="foo bar"), fail closed if unbalanced
        if '"' in raw_tok or "'" in raw_tok:
            try:
                parsed_piece = shlex.split(raw_tok, posix=True)
            except ValueError:
                return tokens, True
            if parsed_piece:
                tokens.extend(parsed_piece)
            continue

        ended_sentence = raw_tok.endswith((".", ",", ":"))
        tok = raw_tok.rstrip(".,:?)")
        if not tok:
            break
        tok_lower = tok.lower()
        prev_is_flag = bool(tokens and tokens[-1].startswith("-"))
        if tok_lower in _PROSE_TERMINATORS and not prev_is_flag:
            break
        if re.match(r"^https?://", tok, re.IGNORECASE) and is_git_clone:
            tokens.append(tok)
        elif re.match(r"^[A-Za-z0-9_@./:=<>\-\+\[\],~^!]+$", tok):
            tokens.append(tok)
        else:
            break
        if ended_sentence and tokens:
            break

    return tokens, False


def _extract_commands(text: str) -> list[str]:
    """Extract complete package-install, extras, flags, quoted, chained, script, and backticked CLI commands."""
    if not text:
        return []

    commands: list[str] = []

    # 1. Inspect every inline backticked code span that looks like a CLI or chained shell command
    for bt_match in _BACKTICK_CODE_RE.finditer(text):
        snippet = " ".join(bt_match.group(1).strip().split())
        if snippet and _SUSPICIOUS_BACKTICK_CLI_RE.search(snippet):
            commands.append(snippet)

    # 2. Extract unquoted & quoted-arg script/interpreter executions preserving
    # positional arguments, flags, quoted arguments, and shell operators.
    for smatch in _SCRIPT_EXEC_RE.finditer(text):
        prefix = " ".join(smatch.group(0).strip().split())
        rest = text[smatch.end():]
        enclosing_quote = (
            text[smatch.start() - 1]
            if smatch.start() > 0 and text[smatch.start() - 1] in ('"', "'")
            else None
        )
        line_segment = re.split(r"[\r\n`()]", rest, maxsplit=1)[0]
        if enclosing_quote and enclosing_quote in line_segment:
            line_segment = line_segment.split(enclosing_quote, 1)[0]

        if _SHELL_CHAIN_RE.search(line_segment):
            chained = f"{prefix} {' '.join(line_segment.strip().rstrip('.,:').split())}".strip()
            commands.append(chained)
            continue

        extra_args, unparseable = _scan_quoted_aware_args(line_segment, prefix)
        if unparseable:
            # Fail closed on script command-like text whose argument boundaries cannot be parsed
            commands.append(f"{prefix} {' '.join(line_segment.strip().split())}".strip())
        elif extra_args:
            commands.append(f"{prefix} {' '.join(extra_args)}".strip())
        else:
            commands.append(prefix)

    # 3. Extract inline/unquoted & quoted-arg CLI commands preserving [extras], flags, versions, and chains
    for match in _COMMAND_START_RE.finditer(text):
        prefix = " ".join(match.group(0).split())
        rest = text[match.end():]
        # If the command itself began right after an enclosing quote (e.g. "pip install vllm"),
        # end the candidate segment at the matching closing quote.
        enclosing_quote = text[match.start() - 1] if match.start() > 0 and text[match.start() - 1] in ('"', "'") else None
        line_segment = re.split(r"[\r\n`()]", rest, maxsplit=1)[0]
        if enclosing_quote and enclosing_quote in line_segment:
            line_segment = line_segment.split(enclosing_quote, 1)[0]

        if _SHELL_CHAIN_RE.search(line_segment):
            chained_full = f"{prefix} {' '.join(line_segment.strip().rstrip('.,:').split())}"
            commands.append(chained_full)
            continue

        arg_tokens, unparseable = _scan_quoted_aware_args(line_segment, prefix)
        if unparseable:
            # Fail closed on command-like text that cannot be parsed completely
            commands.append(f"{prefix} {' '.join(line_segment.strip().split())}".strip())
        elif arg_tokens:
            commands.append(f"{prefix} {' '.join(arg_tokens)}")

    # Deduplicate preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for cmd in commands:
        key = cmd.lower()
        if key not in seen:
            seen.add(key)
            unique.append(cmd)
    return unique


def _extract_quantitative_claims(text: str) -> list[tuple[str, str]]:
    """Extract quantitative claims (digits, prose percents/multipliers, specs, versions)."""
    claims: list[tuple[str, str]] = []
    if not text:
        return claims

    # Remove URLs first so numeric path segments / dates inside URLs aren't treated as metrics
    text_no_urls = _URL_RE.sub(" ", text)

    for kind, regex in _QUANT_SPEC_PATTERNS:
        for match in regex.finditer(text_no_urls):
            if kind == "percent":
                claims.append((kind, f"{_normalize_number(match.group(1))}%"))
            elif kind == "multiplier":
                claims.append((kind, f"{_normalize_number(match.group(1))}x"))
            elif kind == "currency":
                val = re.sub(r"\s+", "", match.group(1)).lower()
                claims.append((kind, f"${_normalize_number(val)}"))
            elif kind == "tech_spec":
                num = _normalize_number(match.group(1))
                unit = match.group(2).lower()
                if unit == "million":
                    unit = "m"
                elif unit == "billion":
                    unit = "b"
                elif unit.endswith("s") and unit not in ("ms", "tok/s"):
                    unit = unit[:-1]
                claims.append((kind, f"{num}{unit}"))
            elif kind == "version":
                claims.append((kind, match.group(1).lower()))

    for match in _PROSE_NUM_WORD_RE.finditer(text_no_urls):
        phrase = " ".join(match.group(0).lower().split())
        claims.append(("prose_quant", phrase))

    for match in _PROSE_MULTIPLIER_RE.finditer(text_no_urls):
        claims.append(("prose_multiplier", match.group(1).lower()))

    # Unitless & percentage benchmark scores (e.g. "scores 92.5 on MMLU", "MMLU: 92.5", "SWE-bench Verified 64.2")
    for match in _SCORE_BEFORE_BENCH_RE.finditer(text_no_urls):
        num = _normalize_number(match.group(1))
        bench = " ".join(match.group(2).lower().split())
        claims.append(("benchmark_score", f"{bench}:{num}"))

    for match in _BENCH_BEFORE_SCORE_RE.finditer(text_no_urls):
        bench = " ".join(match.group(1).lower().split())
        num = _normalize_number(match.group(2))
        claims.append(("benchmark_score", f"{bench}:{num}"))

    for match in _GENERIC_SCORE_PHRASE_RE.finditer(text_no_urls):
        num = _normalize_number(match.group(1))
        claims.append(("score_value", num))

    return claims


def _quantitative_claim_supported(
    kind: str,
    normalized_claim: str,
    evidence_claims: set[tuple[str, str]],
    evidence_norm: str,
) -> bool:
    """Check whether a normalized quantitative/spec claim is supported by source evidence."""
    if (kind, normalized_claim) in evidence_claims:
        return True

    if kind == "tech_spec":
        if normalized_claim == "1m" and (
            "million" in evidence_norm or "1,000,000" in evidence_norm or "1000000" in evidence_norm
        ):
            return True
        if normalized_claim == "1b" and (
            "billion" in evidence_norm or "1,000,000,000" in evidence_norm
        ):
            return True
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([a-z/]+)", normalized_claim)
        if m:
            num, unit = m.group(1), m.group(2)
            if re.search(rf"\b{re.escape(num)}\s*{re.escape(unit)}s?\b", evidence_norm):
                return True
    elif kind == "version":
        bare = normalized_claim.lstrip("v")
        if re.search(rf"(?<![0-9.]){re.escape(bare)}(?![0-9.])", evidence_norm):
            return True
    elif kind == "currency":
        bare = normalized_claim.lstrip("$")
        if re.search(rf"\${re.escape(bare)}(?![0-9.,kmb])", evidence_norm, re.IGNORECASE):
            return True
    elif kind in ("prose_quant", "prose_multiplier"):
        return normalized_claim in evidence_norm
    elif kind == "benchmark_score":
        # Bind benchmark name and exact normalized numeric score to the SAME source sentence.
        bench, _, num = normalized_claim.partition(":")
        if not bench or not num:
            return False
        num_re = re.compile(rf"(?<![0-9.]){re.escape(num)}(?![0-9.])")
        bench_re = re.compile(rf"\b{re.escape(bench)}\b", re.IGNORECASE)
        for sent in _split_sentences(evidence_norm):
            if bench_re.search(sent) and num_re.search(sent):
                return True
        return False
    elif kind == "score_value":
        num_re = re.compile(rf"(?<![0-9.]){re.escape(normalized_claim)}(?![0-9.])")
        return bool(num_re.search(evidence_norm))

    return False


def _verify_metric_and_direction_binding(
    generated_text: str,
    evidence_text: str,
) -> list[str]:
    """Ensure quantitative claims (percent/multiplier) match source metric and direction."""
    violations: list[str] = []
    evidence_sentences = _split_sentences(evidence_text)
    ev_indexed = [
        (sent, set(_extract_quantitative_claims(sent)), *_extract_metrics_and_direction(sent))
        for sent in evidence_sentences
    ]

    for gen_sent in _split_sentences(generated_text):
        gen_claims = [
            c for c in _extract_quantitative_claims(gen_sent)
            if c[0] in ("percent", "multiplier")
        ]
        if not gen_claims:
            continue
        gen_metrics, gen_dirs = _extract_metrics_and_direction(gen_sent)
        if not gen_metrics and not gen_dirs:
            continue

        for kind, norm_claim in gen_claims:
            matching_ev = [row for row in ev_indexed if (kind, norm_claim) in row[1]]
            if not matching_ev:
                continue  # Already caught by value-existence check

            # Bind metric and direction to the SAME source sentence/claim so e.g.
            # "Latency decreases by 10%. Throughput increases by 10%." cannot verify
            # "Latency increases by 10%".
            scoped_ev = matching_ev
            if gen_metrics:
                ev_with_metrics = [row for row in matching_ev if row[2]]
                if ev_with_metrics:
                    metric_matched = [row for row in ev_with_metrics if gen_metrics & row[2]]
                    if not metric_matched:
                        violations.append(
                            f"metric_mismatch:{norm_claim}:claimed={sorted(gen_metrics)}:source={sorted(ev_with_metrics[0][2])}"
                        )
                        continue
                    scoped_ev = metric_matched

            if len(gen_dirs) == 1:
                gen_dir = next(iter(gen_dirs))
                ev_unambig_dirs = [row[3] for row in scoped_ev if len(row[3]) == 1]
                if ev_unambig_dirs and not any(gen_dir in d for d in ev_unambig_dirs):
                    violations.append(
                        f"direction_mismatch:{norm_claim}:claimed={gen_dir}:source={sorted(ev_unambig_dirs[0])}"
                    )

    return violations


def validate_summary_payload(
    parsed: object,
    required_fields: tuple[str, ...] | list[str],
    enum_constraints: dict[str, set[str] | tuple[str, ...]] | None = None,
    min_field_length: int = 3,
) -> tuple[bool, list[str]]:
    """Strictly validate required structured summary fields, types, and enum constraints."""
    errors: list[str] = []
    if not isinstance(parsed, dict) or not parsed:
        return False, ["empty_or_non_dict_payload"]

    enum_map = {
        k: {str(v).strip().lower() for v in vals}
        for k, vals in (enum_constraints or {}).items()
    }

    for field in required_fields:
        val = parsed.get(field)
        if not isinstance(val, str) or len(val.strip()) < min_field_length:
            errors.append(f"invalid_or_missing_field:{field}")
            continue
        if field in enum_map and val.strip().lower() not in enum_map[field]:
            errors.append(f"invalid_enum:{field}:{val!r}")

    for field, allowed in enum_map.items():
        if field in parsed and field not in required_fields:
            val = parsed.get(field)
            if not isinstance(val, str) or val.strip().lower() not in allowed:
                errors.append(f"invalid_enum:{field}:{val!r}")

    return len(errors) == 0, errors


def verify_summary_grounding(
    generated: dict,
    source_item: dict,
    required_fields: tuple[str, ...] | list[str] | None = None,
    enum_constraints: dict[str, set[str] | tuple[str, ...]] | None = None,
) -> tuple[bool, list[str]]:
    """Verify generated summary against source item using deterministic artifact checks.

    Checks:
      0. Strict non-empty dict & required fields/types/enum validation.
      1. Every URL across ALL string fields in `generated` must match source item URL or
         appear in source evidence text (canonicalized).
      2. Every complete CLI/install command (including `[extras]`, flags, versions, shell
         chains, and backticked CLI snippets) must appear in source evidence text.
      3. Every quantitative/spec/prose-percent/multiplier claim must be supported by source evidence.
      4. Numeric percent/multiplier claims must match source metric bucket and direction polarity.

    Scope: deterministic artifact verification ONLY (does not prove semantic factuality).
    """
    violations: list[str] = []

    if required_fields is not None:
        schema_ok, schema_errors = validate_summary_payload(
            generated,
            required_fields=required_fields,
            enum_constraints=enum_constraints,
        )
        if not schema_ok:
            violations.extend(schema_errors)
            return False, violations
    elif not isinstance(generated, dict) or not generated:
        return False, ["empty_or_non_dict_payload"]

    title = source_item.get("title", "") or ""
    article = source_item.get("article_text", "") or ""
    raw_summary = (
        source_item.get("raw_summary")
        if source_item.get("raw_summary") is not None
        else source_item.get("summary", "")
    ) or ""
    source_url = (source_item.get("url", "") or "").strip()

    evidence_text = f"{title}\n{raw_summary}\n{article}\n{source_url}"
    evidence_norm = " ".join(evidence_text.lower().split())

    allowed_urls: set[str] = set()
    if source_url:
        allowed_urls.add(canonicalize_url(source_url))
    for u in _extract_urls(evidence_text):
        allowed_urls.add(canonicalize_url(u))

    all_string_values = [v for v in generated.values() if isinstance(v, str)]
    combined_generated = "\n".join(all_string_values)

    # 1. Verify all URLs across entire generated payload
    for found_url in _extract_urls(combined_generated):
        canon_found = canonicalize_url(found_url)
        if canon_found not in allowed_urls:
            violations.append(f"fabricated_url:{found_url}")

    # 2. Verify all complete CLI/install/quoted/chained/extra commands via canonical token tuples & strict boundaries
    evidence_cmds_raw = _extract_commands(evidence_text)
    evidence_commands = {cmd.lower() for cmd in evidence_cmds_raw}
    evidence_cmd_tuples = {
        toks for cmd in evidence_cmds_raw if (toks := _tokenize_command_conservative(cmd)) is not None
    }
    for found_cmd in _extract_commands(combined_generated):
        cmd_lower = found_cmd.lower()
        if cmd_lower in evidence_commands:
            continue
        found_tokens = _tokenize_command_conservative(found_cmd)
        if found_tokens is not None and found_tokens in evidence_cmd_tuples:
            continue
        # Conservative fallback: exact token-bounded literal match in source text
        # (never prefix-matching e.g. `pip install torch` inside `pip install torchao`).
        cmd_boundary_re = re.compile(
            rf"(?<![A-Za-z0-9_@./:=<>\-\+\[\],~^!]){re.escape(cmd_lower)}(?![A-Za-z0-9_@./:=<>\-\+\[\],~^!])"
        )
        if not cmd_boundary_re.search(evidence_norm):
            violations.append(f"fabricated_command:{found_cmd}")

    # 3. Verify quantitative claims, technical specs, prose percents, and version numbers
    evidence_claims = set(_extract_quantitative_claims(evidence_text))
    for kind, norm_claim in _extract_quantitative_claims(combined_generated):
        if not _quantitative_claim_supported(kind, norm_claim, evidence_claims, evidence_norm):
            violations.append(f"unverified_{kind}:{norm_claim}")

    # 4. Verify numerical claims match their source metric bucket and direction polarity
    violations.extend(_verify_metric_and_direction_binding(combined_generated, evidence_text))

    return len(violations) == 0, violations
