"""Replay the original structured-fields fixture with and without its claim."""
import json
from unittest.mock import patch

import pytest

from src.news_summarizer import summarize_release


@pytest.mark.parametrize("supported", [False, True], ids=["unsubstantiated", "explicit-source"])
def test_comparison_requires_evidence(sample_paper, supported):
    response = {
        "what_shipped": "OpenAI released GPT-4o mini in the API.",
        "capabilities": "128K context with function calling and JSON mode, benchmarked close to GPT-4o.",
        "availability": "Generally available in the API at $0.15 per 1M input tokens.",
        "why_it_matters": "Drops the price floor for GPT-4-class quality on high-volume workloads.",
        "caveats": "Benchmark numbers are self-reported with no independent evaluation.",
        "release_type": "model",
    }
    item = dict(sample_paper)
    if supported:
        item["summary"] += " " + response["why_it_matters"]
    with patch("src.news_summarizer._call_openai", return_value=json.dumps(response)):
        result = summarize_release(item, "fake")
    assert result["grounding_passed"] is supported
    if supported:
        assert result["why_it_matters"] == response["why_it_matters"]
    else:
        assert result["grounding_status"] == "failed_grounding"
        assert any("version" in v for v in result["grounding_violations"])
        assert "why_it_matters" not in result
        assert result["raw_summary"] == sample_paper["summary"]
