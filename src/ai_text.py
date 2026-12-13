"""Shared helpers for preparing untrusted research text for LLM prompts."""

import re

# Zero-width and bidirectional override characters often used to obfuscate prompt injections
_INVISIBLE_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")

_INJECTION_PATTERNS = [
    r"ignore\s+(?:all\s+)?(?:previous|above|prior|system)\s+instructions?",
    r"disregard\s+(?:all\s+)?(?:previous|above|prior|system)(?:\s+instructions?)?",
    r"forget\s+(?:everything|all|previous|above)",
    r"override\s+(?:previous|above|all|system)\s+instructions?",
    r"new\s+instructions?\s*:",
    r"###\s*(?:system|instructions?|prompt)",
    r"(?:^|\s)system\s*:",
    r"(?:^|\s)assistant\s*:",
    r"(?:^|\s)developer\s*:",
    r"(?:^|\s)user\s*:",
    r"\[INST\]",
    r"\[/INST\]",
    r"<\|.*?\|>",
    r"<\s*/?\s*(?:system|instructions?|prompt|untrusted_source|untrusted_candidates|candidate)\b[^>]*>",
]


def sanitize_prompt_text(text: str, max_length: int = 500) -> str:
    """
    Sanitize untrusted text to reduce prompt-injection risk in model inputs.

    - Removes control, zero-width, and bidi-override characters
    - Filters common instruction-overriding, role-spoofing, and delimiter-breakout patterns
    - Truncates overly long content
    """
    if not text:
        return ""

    text = _INVISIBLE_CHARS_RE.sub("", str(text))

    for pattern in _INJECTION_PATTERNS:
        text = re.sub(pattern, "[FILTERED]", text, flags=re.IGNORECASE)

    # Neutralize triple-backtick fence breakouts inside untrusted text
    text = text.replace("```", "'''")

    if len(text) > max_length:
        text = text[:max_length] + "..."

    return text.strip()


def wrap_untrusted_text(text: str, tag: str = "untrusted_source", max_length: int = 500) -> str:
    """Sanitize and wrap untrusted external content in explicit XML-like delimiters."""
    safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "", tag) or "untrusted_source"
    cleaned = sanitize_prompt_text(text, max_length=max_length)
    # Extra guarantee that closing delimiter cannot appear inside payload
    cleaned = re.sub(rf"</\s*{re.escape(safe_tag)}\s*>", "[FILTERED]", cleaned, flags=re.IGNORECASE)
    return f"<{safe_tag}>{cleaned}</{safe_tag}>"
