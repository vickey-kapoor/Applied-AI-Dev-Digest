"""Model identities and release versions must come from primary evidence."""
import json
from unittest.mock import patch

import pytest

from src.grounding import verify_summary_grounding
from src.news_summarizer import SUMMARY_FIELDS, summarize_release


@pytest.mark.parametrize("source,claim", [
    ("GPT-5.4", "GPT-5.5"),
    ("GPT-5.5", "GPT-9.9"),
    ("GPT-5.4 and Claude 5.5", "GPT-5.5"),
    ("GPT-5.40", "GPT-5.4"),
    ("GPT-4o", "GPT-4"),
    ("GPT-4o mini", "GPT-4-class quality"),
    ("GPT-5.4", "GPT‑5.5"),
    ("Claude Sonnet 4.5", "Claude Sonnet 4.6"),
    ("Claude Opus 4.5", "Claude Sonnet 4.5"),
    ("Gemini 2.5 Pro", "Gemini 2.5 Flash"),
    ("Qwen2.5", "Qwen3.5"),
    ("DeepSeek-V3", "DeepSeek-V4"),
    ("vLLM 0.20.1", "vLLM 0.21.0"),
    ("Release 1.2.3", "Release 1.2.4"),
    ("1.2.3", "1.2.4"),
    ("Costs $5.5", "version 5.5"),
    ("v2.1.0-rc1", "v2.1.0-rc2"),
    ("https://example.org/GPT-5.5", "GPT-5.5"),
])
def test_reject_unverified_version(source, claim):
    ok, errors = verify_summary_grounding(
        {"caveats": claim}, {"article_text": source, "raw_summary": "", "summary": claim}
    )
    assert not ok
    assert any("version" in error for error in errors)


@pytest.mark.parametrize("source,claim", [
    ("GPT-5.4", "gpt 5.4"),
    ("GPT‑5.4", "GPT-5.4"),
    ("Claude Sonnet 4.5", "Claude Sonnet 4.5"),
    ("Qwen2.5", "Qwen 2.5"),
    ("Gemini 2.5 Pro", "Gemini 2.5"),
    ("vLLM v0.20.1", "vLLM 0.20.1"),
    ("Release 1.2.3", "v1.2.3"),
    ("v1.2.3-rc1.", "release 1.2.3-rc1"),
    ("Latency is 1.5 ms", "Latency is 1.5 ms"),
])
def test_supported_versions(source, claim):
    assert verify_summary_grounding({"what_shipped": claim}, {"title": source}) == (True, [])


@pytest.mark.parametrize("version,passed", [("5.4", True), ("5.5", False)])
def test_generated_brief_version(version, passed):
    item = {"title": "Tool calling update", "url": "https://openai.com/test",
            "summary": "OpenAI launches GPT-5.4 with improved reasoning and tool calling in the developer API."}
    body = dict.fromkeys(SUMMARY_FIELDS, "Not stated.")
    body.update(what_shipped=f"OpenAI launches GPT-{version} with tool calling.", release_type="model")
    with patch("src.news_summarizer._call_openai", return_value=json.dumps(body)):
        result = summarize_release(item, "fake")
    assert result["grounding_passed"] is passed
    if not passed:
        assert result["grounding_status"] == "failed_grounding"
        assert "what_shipped" not in result


@pytest.mark.parametrize("plain,explicit", [
    ("PyTorch 2.5", "PyTorch version 2.5"),
    ("PyTorch 2.5", "PyTorch release v2.5"),
    ("PyTorch 2.5", "PyTorch v2.5"),
    ("Claude Sonnet 4.5", "Claude Sonnet version 4.5"),
    ("Gemini 2.5 Pro", "Gemini release 2.5 Pro"),
    ("vLLM 0.20.1", "vLLM version 0.20.1"),
])
def test_explicit_release_wording_is_interchangeable(plain, explicit):
    for source, claim in [(plain, explicit), (explicit, plain)]:
        assert verify_summary_grounding({"what_shipped": claim}, {"article_text": source}) == (True, [])


@pytest.mark.parametrize("source,claim", [
    ("PyTorch 2.5 and Ray 2.6", "PyTorch version 2.6"),
    ("PyTorch version 2.5", "Ray version 2.5"),
    ("Gemini 2.5 Pro", "Gemini version 2.5 Flash"),
    ("Release 2.5", "PyTorch release 2.5"),
    ("PyTorch 2.5", "PyTorch version 2.5-rc1"),
])
def test_explicit_release_still_requires_matching_identity(source, claim):
    assert not verify_summary_grounding({"what_shipped": claim}, {"article_text": source})[0]
