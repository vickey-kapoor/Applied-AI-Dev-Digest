"""Exact, bounded engineering quantities for deterministic grounding."""

from dataclasses import dataclass
from decimal import Decimal
import re

_POWERS = {"": 0, "k": 3, "thousand": 3, "m": 6, "million": 6,
           "b": 9, "billion": 9, "t": 12, "trillion": 12}
_SCALE = "|".join(sorted(filter(None, _POWERS), key=len, reverse=True))
_UNITS = {
    "token": "tokens?|toks?", "parameter": "params?|parameters?",
    "gpu": "gpus?", "tpu": "tpus?", "h100": "h100s?", "b200": "b200s?",
    "commit": "commits?", "contributor": "contributors?", "request": "requests?",
    "ms": "ms|milliseconds?", "second": "s|seconds?|secs?",
    "minute": "min|minutes?", "hour": "hrs?|hours?",
    "watt": "w|watts?", "joule": "j|joules?", "kwh": "kwh",
    "tps": "tps", "qps": "qps", "rps": "rps", "fps": "fps",
    "us": "us|µs|μs|microseconds?", "ns": "ns|nanoseconds?",
    "byte": "bytes?", "bit": "bits?",
    **{u: u + "s?" for u in ("kbit", "mbit", "gbit", "tbit", "pbit", "ebit",
                             "kibit", "mibit", "gibit", "tibit", "pibit", "eibit")},
    **{u: u for u in ("kb", "mb", "gb", "tb", "pb", "kib", "mib", "gib", "tib", "pib",
                       "hz", "khz", "mhz", "ghz", "bps", "kbps", "mbps", "gbps", "tbps",
                       "flops", "gflops", "tflops", "pflops", "mw", "kw")},
    "percent": "percent|pct|per cent", "multiplier": "x|fold|times",
    "sample": "samples?", "document": "documents?", "user": "users?",
}
_UNIT = "|".join(f"(?P<{name}>{pattern})" for name, pattern in _UNITS.items())
# Consume the entire numeral before validation. A malformed group must never
# become evidence via a valid-looking suffix (e.g. 1,00,000 or 1e6).
_WORDS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_WORD = "|".join(_WORDS + _TENS[1:] + ["hundred"])
_COUNT_WORDS = {word: i for i, word in enumerate(_WORDS)}
for tens, word in enumerate(_TENS, start=2):
    for ones in range(10):
        phrase = word if not ones else f"{word} {_WORDS[ones]}"
        _COUNT_WORDS[phrase] = tens * 10 + ones

_NUMBER = re.compile(
    r"(?<![\w.])(?P<money>\$\s*)?(?P<number>[+-]?(?:\d+(?:[.,_]\d+)*|\.\d+)"
    rf"(?:e[+-]?\d+)?|a(?=\s+(?:thousand|million|billion|trillion)\b)|(?:{_WORD})\b(?:[ -]+(?:{_WORD})\b)*)", re.I)
_VALID = re.compile(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
_SUFFIX = re.compile(
    rf"[ \t-]*(?P<scale>{_SCALE})?\b[ \t-]*(?:(?:input|output|context|training|cached)[ \t-]+)?"
    rf"(?:{_UNIT})\b", re.I)
_BARE_UNIT = re.compile(rf"[ \t-]*(?:{_UNIT})\b", re.I)
_MAGNITUDE = re.compile(rf"[ \t]*(?P<scale>{_SCALE})\b", re.I)
_RATE = re.compile(r"[ \t]*(?:/|per\b)[ \t]*(s|sec(?:ond)?s?|min(?:ute)?s?|hours?|requests?)\b", re.I)
_PERCENT = re.compile(r"[ \t]*%")
_PER = re.compile(r"[ \t]*(?:/|per\b)[ \t]*", re.I)
_CONTEXT = re.compile(r"\b(input|output|context|training|cached|latency|throughput|memory)\b", re.I)


@dataclass(frozen=True)
class Quantity:
    value: Decimal
    unit: str
    context: frozenset[str]
    denominator: tuple[Decimal, str] | None = None


def _value(raw: str, scale: str) -> Decimal | None:
    if raw == "a":
        raw = "1"
    if raw in _WORDS:
        raw = str(_WORDS.index(raw))
    if raw.startswith("+"):
        raw = raw[1:]
    if len(raw) > 128 or not _VALID.fullmatch(raw):
        return None
    # Adjust the exponent directly, avoiding both binary floats and Decimal
    # arithmetic's default 28-significant-digit rounding.
    sign, digits, exp = Decimal(raw.replace(",", "")).as_tuple()
    return Decimal((sign, digits, exp + _POWERS[scale]))


def _with_rate(text: str, unit: str, end: int) -> tuple[str, int]:
    rate = _RATE.match(text, end)
    if rate:
        basis = rate[1]
        if basis.startswith("s"):
            basis = "s"
        elif basis.startswith("min"):
            basis = "min"
        else:
            basis = basis.rstrip("s")
        unit += "/" + basis
        end = rate.end()
    return unit, end


def _suffix(text: str, pos: int) -> tuple[str, str, int]:
    if percent := _PERCENT.match(text, pos):
        return "", "percent", percent.end()
    match = _SUFFIX.match(text, pos) or _BARE_UNIT.match(text, pos)
    if match and match.lastgroup is not None:
        unit, end = _with_rate(text, match.lastgroup, match.end())
        return match.groupdict().get("scale") or "", unit, end
    magnitude = _MAGNITUDE.match(text, pos)
    if magnitude:
        return magnitude["scale"], "count", magnitude.end()
    return "", "", pos


_SYMBOL = re.compile(r"[ \t]*([a-zA-Z\u00b5\u03bc]{1,16})\b")
_ENGINEERING = re.compile(
    r"\b(latency|memory|throughput|bandwidth|capacity)\b"
    r"(?:\s+(?:of|is|was|equals|reaches|reached))?\s*[:=]?\s*$", re.I,
)


def _unrecognized_suffix(text: str, number: re.Match) -> tuple[str, int] | None:
    """Return a literal count, an ambiguous symbol (empty unit), or no claim."""
    symbol = _SYMBOL.match(text, number.end())
    if not symbol:
        return None
    prefix = text[max(0, number.start() - 40):number.start()]
    metric = _ENGINEERING.search(prefix)
    # Number words outside metric counts also introduce ordinary prose.
    if not metric and not any(c.isdigit() for c in number["number"]):
        return None
    name = symbol[1]
    if re.fullmatch(r"[a-z]{1,8}(?:bps|hz|flops|bytes|bits)", name, re.I):
        return "", symbol.end()
    # A timezone following an ISO date does not qualify its day as a measurement.
    if re.search(r"\b\d{4}-\d{2}-\d{2}$", text[max(0, number.end() - 11):number.end()]):
        return None
    if name.isupper() and len(name) >= 2:
        # Decide here so the metric fallback cannot reinterpret an acronym
        # modifying a noun ("Capacity: 3 API endpoints") as a unit.
        if re.match(r"(?:\s+|-)(?!per\b)[a-zA-Z]", text[symbol.end():], re.I):
            return None
        if not metric or len(name) > 5:
            return "", symbol.end()
    if not metric or len(name) > 5 or name.lower() in {
        "is", "was", "in", "on", "at", "for", "to", "with", "per"
    }:
        return None
    # Match separated nouns including title case and plural acronyms.
    # Keep opaque uppercase symbols case-sensitive. Known units were
    # already parsed by _suffix, and _value normalizes numbers on both sides.
    if symbol.start(1) > number.end() and name.isascii():
        noun = name.lower() if name.istitle() else name
        return f"literal:{metric[1].lower()}:{noun}", symbol.end()
    return "", symbol.end()


def _count_value(raw: str) -> Decimal | None:
    """Parse only complete English count phrases through 999."""
    phrase = " ".join(raw.replace("-", " ").split())
    prefix, hundred, rest = phrase.partition(" hundred")
    if not hundred:
        return Decimal(_COUNT_WORDS[phrase]) if phrase in _COUNT_WORDS else None
    if prefix not in _WORDS[1:10]:
        return None
    remainder = _COUNT_WORDS.get(rest.strip()) if rest else 0
    if remainder is None or (rest and not remainder):
        return None
    return Decimal(_WORDS.index(prefix) * 100 + remainder)


# "Qwen3.8-27B" and "Gemma-3-12B" name a model. The hyphen before the size is
# not a range, unlike "3-7B models", where the text before it is only a number.
_SIZED_MODEL = re.compile(
    r"(?<![\w.-])(?P<name>[a-z][\w.]*(?:-[\w.]+)*-)(?P<size>\d+(?:\.\d+)?[kmbt])"
    r"(?P<variant>(?:-\w+(?:\.\w+)*)*)(?!\w)"
)


def _sized_models(text: str):
    """Yield each sized model name with the value of its size."""
    for match in _SIZED_MODEL.finditer(text):
        if match["name"][-2].isdigit():
            size = match["size"]
            value = _value(size[:-1], size[-1])
            if value is not None:
                yield match, value


def _specs(original: str):
    """Yield complete spans, including optional rates and price denominators."""
    text = original.lower()
    pos = 0
    sized = {match.start("size"): match.end("size") for match, _ in _sized_models(text)}
    while number := _NUMBER.search(text, pos):
        if number.start("number") in sized:
            # quantities() binds this size to the complete model name.
            pos = sized[number.start("number")]
            continue
        pos = number.end()
        scale, unit, end = _suffix(text, pos)
        denominator = None
        if number["money"]:
            unit = "usd"
            magnitude = _MAGNITUDE.match(text, pos)
            scale = magnitude["scale"] if magnitude else ""
            end = magnitude.end() if magnitude else pos
            per = _PER.match(text, end)
            if per:
                count = _NUMBER.match(text, per.end())
                factor, basis, end = _suffix(text, count.end() if count else per.end())
                divisor = _value(count["number"] if count else "1", factor)
                if not divisor or divisor < 0 or not basis or basis == "count":
                    yield number.start(), end, None
                    pos = end
                    continue
                denominator = divisor, basis
        if not unit:
            suffix = _unrecognized_suffix(original, number)
            if suffix is None:
                continue
            unit, end = suffix
            if not unit:
                yield number.start(), end, None
                continue
            unit, end = _with_rate(text, unit, end)
        raw = number["number"]
        if unit.startswith("literal:") and raw[0].isalpha():
            value = _count_value(raw)
        else:
            value = _value(raw, scale)
        pos = end
        if (_PER.match(text, end) or _MAGNITUDE.match(text, end)
                or re.search(r"\d\s*(?:-|to)\s*$", text[:number.start()])):
            value = None
        spec = (value, unit, denominator) if value is not None else None
        yield number.start(), end, spec


_SEPARATOR = re.compile(r"\b(?:with|plus|vs|versus|compared to|and|or)\b|[,;()/]")


def quantities(clause: str):
    """Each qualifier belongs to at most one span. Reject uncertain bindings."""
    # Preserve the bit/byte distinction before case folding unit symbols.
    text = re.sub(r"(?<![a-zA-Z])([kKMGTPE]i?)b\b", r"\1bit", clause)
    text = text.replace("\uff0d", "-").replace("\ufe63", "-").replace("\u00a0", " ").replace("\u202f", " ")
    text = re.sub(r"([+−-])\s*\$\s*(?=\d)", r"$\1", text)
    text = re.sub(r"([+−-])\s*(?=\d)", lambda m: "+" if m[1] == "+" else "-", text)
    # Literal counts carry their metric in the unit key. Check them
    # independently so they cannot consume the context of a total
    # measurement, as in "Memory: 3 pages totaling 12 KB".
    spans = []
    for match, value in _sized_models(text.lower()):
        yield Quantity(value, "count", frozenset())
        # A full name also supports its shorter forms: Qwen4-35B-A3B is a
        # Qwen4-35B. Every form of a claimed name must appear in the source.
        name = match["name"] + match["size"]
        yield Quantity(value, f"model:{name}", frozenset())
        for part in match["variant"].split("-")[1:]:
            name += "-" + part
            yield Quantity(value, f"model:{name}", frozenset())
    for start, end, spec in _specs(text):
        if spec is not None and spec[1].startswith("literal:"):
            value, unit, denominator = spec
            yield Quantity(value, unit, frozenset(), denominator)
        else:
            spans.append((start, end, spec))
    text = text.lower()
    left = 0
    for index, (start, end, spec) in enumerate(spans):
        right = len(text)
        if index + 1 < len(spans):
            next_start = spans[index + 1][0]
            separator = _SEPARATOR.search(text, end, next_start)
            if separator:
                right = separator.start()
            elif _CONTEXT.search(text, end, next_start):
                # A qualifier between two unseparated values could modify either.
                yield None
                return
            else:
                right = end
        context = frozenset(_CONTEXT.findall(text, left, right))
        left = right
        if spec is None or {"input", "output"} <= context:
            yield None
            continue
        value, unit, denominator = spec
        yield Quantity(value, unit, context, denominator)


def unsupported_quantities(generated: list[str], evidence: list[str]) -> list[str]:
    supported = {q for clause in evidence for q in quantities(clause) if q is not None}
    errors = []
    for clause in generated:
        for claim in quantities(clause):
            if claim is None:
                errors.append("ambiguous_quantity")
            elif not any(
                claim.value == source.value and claim.unit == source.unit
                and claim.denominator == source.denominator and claim.context <= source.context
                for source in supported
            ):
                errors.append(f"unverified_{'currency' if claim.unit == 'usd' else 'tech_spec'}:"
                              f"{claim.value} {claim.unit}")
    return errors
