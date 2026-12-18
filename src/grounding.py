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

from src.quantities import unsupported_quantities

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
    r"(?<![A-Za-z0-9_./])\./[A-Za-z0-9_./-]+"
    r")",
    re.IGNORECASE,
)
_BACKTICK_CODE_RE = re.compile(r"`([^`\r\n]+)`")
_QUOTED_COMMAND = {
    '"': re.compile(r'((?:\\[^\r\n]|[^"\\\r\n])*)"'),
    "'": re.compile(r"((?:\\[^\r\n]|[^'\\\r\n])*)'"),
}
_SHELL_CHAIN_RE = re.compile(r"(?:&&|\|\||;|\|)")
_SUSPICIOUS_BACKTICK_CLI_RE = re.compile(
    r"(?:\b(?:pip3?|uv|npm|pnpm|yarn|cargo|brew|conda|apt(?:-get)?|docker|git|curl|wget|bash|sh|python3?|pytest|uvicorn|node|npx|ollama|vllm|sglang)\b|"
    r"(?:&&|\|\||;|\|))",
    re.IGNORECASE,
)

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
]

# Keep the family attached to its version. A Claude version cannot substantiate
# a GPT claim with the same digits. Never join separate fields across newlines.
_MODEL_ID = re.compile(
    r"\b(?P<family>gpt|claude|gemini|llama|qwen|deepseek|mistral|grok|vllm|sglang|pytorch|ray)"
    r"(?:[ \t-]+(?P<tier>opus|sonnet|haiku))?"
    r"(?:[ \t-]+(?:version|release)[ \t]+)?"
    r"[ \t-]*v?(?P<number>\d+(?:\.\d+)*[a-z]?)\b"
    r"(?P<pre>-(?:rc|alpha|beta|preview|dev|nightly|pre|canary)[a-z0-9]*(?:[.-][a-z0-9]+)*)?"
    r"(?:[ \t-]+(?P<variant>mini|nano|pro|flash|ultra|turbo|opus|sonnet|haiku)\b)?",
    re.I,
)
# Convert complete numeric equality pins to prose before pairing a family
# with a release. Do not truncate wildcards, ranges or release suffixes.
_EXACT_PIN = re.compile(
    r"(?<![\w.-])(?P<package>vllm|sglang|pytorch|ray)[ \t]*==[ \t]*"
    r"(?P<release>v?\d+(?:\.\d+)+(?:-(?:rc|alpha|beta|dev)\d+)?)"
    r"(?=$|[\s,;\"'\x60)\]]|\.(?=\s|$))"
)
# A two-part number needs a release cue to distinguish it from a decimal.
_RELEASE_ID = re.compile(
    r"\b(?:(?:version|release)[ \t]+v?|v|(?=\d+\.\d+\.\d+))"
    r"(?P<number>\d+(?:\.\d+)+(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?)\b", re.I,
)


_INTERFACE_LABEL = re.compile(r"[ \t]+(?:API|SDK|CLI|UI)s?\b")


def _quantity_clauses(text: str) -> list[str]:
    """Keep interface labels after recognized versions out of unit detection."""
    text = _URL_RE.sub(" ", text)
    ends = {m.end() for pattern in (_MODEL_ID, _RELEASE_ID) for m in pattern.finditer(text)}
    # Normalize only the adjacent interface label in the quantity pass.
    # Keep clause boundaries, real units and the independent version check intact.
    text = _INTERFACE_LABEL.sub(lambda m: m[0].lower() if m.start() in ends else m[0], text)
    return _split_sentences(text)


def _version_claims(text: str):
    text = text.lower().translate(str.maketrans("‐‑–−", "----"))
    # Strip only a terminal prose modifier. Preserve the full release suffix
    # in e.g. 2.5.1-rc1-based and never promote it to a stable release.
    text = re.sub(r"(?<=\d)-(?:based|compatible|powered|specific|only)(?=$|[ \t\n,;:!?]|\.(?!\w))", "", text)
    text = _EXACT_PIN.sub(r"\g<package> \g<release>", text)
    for match in _MODEL_ID.finditer(text):
        family, tier, number, pre, variant = match.groups()
        # Separated magnitudes are checked by the quantity verifier even
        # without a following unit noun. Attached identifiers stay bound.
        if number.endswith(("k", "m", "b", "t")) and text[match.start("number") - 1] in " \t-":
            continue
        # A release candidate must never imply the stable build. Keep the
        # suffix in the number, separate from the optional model tier.
        if pre:
            number += pre
        yield "model_version", f"{family}-{number}" + (f":{tier or variant}" if tier or variant else "")
        # A named release also supports the generic version claim extracted
        # from "PyTorch version 2.5". The family check above remains mandatory.
        if "." in number and number[-1].isdigit():
            yield "version", number
    for match in _RELEASE_ID.finditer(text):
        yield "version", match["number"]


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
    parts = re.split(r"(?<=[.!?;,])\s+|\n+|\s+(?:and|while|but|whereas)\s+", text, flags=re.I)
    return [p.strip() for p in parts if p and p.strip()]


def _extract_metrics_and_direction(clause: str) -> tuple[set[str], set[str]]:
    metrics = {name for name, pat in _METRIC_BUCKETS.items() if pat.search(clause)}
    directions: set[str] = set()
    if _DIRECTION_INCREASE_RE.search(clause) or re.search(r"(?<!\w)\+\d", clause):
        directions.add("increase")
    if _DIRECTION_DECREASE_RE.search(clause) or re.search(r"(?<!\w)[-\u2212]\d", clause):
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
    """Parse a command string into case-sensitive tokens via shlex, or None if unparseable."""
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    return tuple(tokens)


def _inline_command(prefix: str, tail: str) -> tuple[str, ...] | None:
    """Keep shell argument boundaries, including empty and partially quoted arguments."""
    if _SHELL_CHAIN_RE.search(tail):
        return _tokenize_command_conservative(prefix + " " + tail.strip().rstrip(".,:"))

    lexer = shlex.shlex(tail, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = shlex.split(prefix)
        while True:
            start = lexer.instream.tell()
            token = lexer.get_token()
            if token is None:
                break
            # Inspect original spelling only to distinguish prose punctuation
            # and connectors from literal quoted argument data.
            raw = tail[start:lexer.instream.tell()].strip()
            # "from <source URL>" is a citation. Ordinary English words
            # (e.g. "test", "in", "a") can be positional arguments.
            rest = tail[lexer.instream.tell():].strip()
            # Require a complete purpose clause. Quoted tokens, filenames
            # and trailing arguments remain part of the command.
            if raw == "to" and re.fullmatch(
                r"(?:start|run|launch|stop) the (?:server|service|application)\.", rest
            ):
                break
            if raw.lower() == "from" and re.fullmatch(r"https?://\S+", rest):
                break
            if raw.lower() == "and" and re.fullmatch(r"(?:see|review)\s+https?://\S+", rest, re.I):
                break
            if raw.endswith((".", ",", ":")):
                if len(token) > 1 or raw != token:
                    words.append(token[:-1])
                break
            words.append(token)
    except ValueError:
        return None
    return tuple(words)


def _extract_commands(text: str) -> list[tuple[str, ...] | None]:
    """Parse each command once. None denotes an unparseable command-like span."""
    commands = []
    for match in _BACKTICK_CODE_RE.finditer(text):
        snippet = match.group(1).strip()
        if (_SUSPICIOUS_BACKTICK_CLI_RE.search(snippet)
                or re.match(r"(?:[./]|[a-zA-Z_])[\w./-]*\s+\S", snippet)):
            commands.append(_tokenize_command_conservative(snippet))

    # Quoted examples have explicit boundaries. Never add an abbreviated
    # inline interpretation of the same example to the evidence set.
    text = _BACKTICK_CODE_RE.sub("\n", text)
    for pattern in (_SCRIPT_EXEC_RE, _COMMAND_START_RE):
        for match in pattern.finditer(text):
            prefix = match.group(0).strip()
            before = text[match.start() - 1] if match.start() else ""
            if before in _QUOTED_COMMAND:
                # The script regex may already have consumed the closing
                # quote. Read from the start and preserve all literal tokens.
                quoted = _QUOTED_COMMAND[before].match(text, match.start())
                commands.append(_tokenize_command_conservative(quoted[1]) if quoted else None)
                continue
            tail = re.split(r"[\r\n`]", text[match.end():], maxsplit=1)[0]
            commands.append(_inline_command(prefix, tail))
    return list(dict.fromkeys(commands))


def _extract_quantitative_claims(text: str) -> list[tuple[str, str]]:
    """Extract quantitative claims (digits, prose percents/multipliers, specs, versions)."""
    claims: list[tuple[str, str]] = []
    if not text:
        return claims

    # Remove URLs first so numeric path segments / dates inside URLs aren't treated as metrics
    text_no_urls = _URL_RE.sub(" ", text)

    claims.extend(_version_claims(text_no_urls))
    for kind, regex in _QUANT_SPEC_PATTERNS:
        for match in regex.finditer(text_no_urls):
            if kind == "percent":
                claims.append((kind, f"{_normalize_number(match.group(1))}%"))
            elif kind == "multiplier":
                claims.append((kind, f"{_normalize_number(match.group(1))}x"))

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
) -> bool:
    """Check whether a normalized quantitative/spec claim is supported by source evidence."""
    if (kind, normalized_claim) in evidence_claims:
        return True

    if kind == "model_version":
        # A named variant also identifies the base family and version.
        return any(k == kind and value.startswith(normalized_claim + ":")
                   for k, value in evidence_claims)

    if kind == "score_value":
        return any(k == "benchmark_score" and v.endswith(":" + normalized_claim)
                   for k, v in evidence_claims)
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
            scoped_ev = [row for row in matching_ev if gen_metrics <= row[2]]
            if not scoped_ev:
                violations.append(f"metric_mismatch:{norm_claim}:claimed={sorted(gen_metrics)}")
            elif gen_dirs and (len(gen_dirs) != 1 or not any(row[3] == gen_dirs for row in scoped_ev)):
                violations.append(f"direction_mismatch:{norm_claim}:claimed={sorted(gen_dirs)}")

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
    evidence_commands = set(_extract_commands(evidence_text))
    for command in _extract_commands(combined_generated):
        if command is None or command not in evidence_commands:
            violations.append(f"fabricated_command:{shlex.join(command) if command else 'unparseable'}")

    # 3. Verify quantitative claims, technical specs, prose percents, and version numbers
    violations.extend(unsupported_quantities(
        _quantity_clauses(combined_generated),
        _quantity_clauses(evidence_text),
    ))
    evidence_claims = set(_extract_quantitative_claims(evidence_text))
    for kind, norm_claim in _extract_quantitative_claims(combined_generated):
        if not _quantitative_claim_supported(kind, norm_claim, evidence_claims):
            violations.append(f"unverified_{kind}:{norm_claim}")

    # 4. Verify numerical claims match their source metric bucket and direction polarity
    violations.extend(_verify_metric_and_direction_binding(combined_generated, evidence_text))

    return len(violations) == 0, violations
