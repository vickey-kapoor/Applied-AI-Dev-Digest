"""Validate generated artifacts before approving the real summary."""
import json
from unittest.mock import Mock, patch

import pytest

from src import news_summarizer as summary
from src.grounding import verify_summary_grounding


@pytest.mark.parametrize("source,claim,expected", [
    ("64 GB memory", "999 GiB memory", False),
    ("64 GiB memory", "64 Gib memory", False),
    ("Latency 64 ms", "Latency 123 xyz", False),
    ("Latency 1 ms", "Latency 1 us", False),
    ("API release", "3 examples illustrate the API.", True),
    ("GPT-4o release", "GPT-4o release", True),
    ("Runtime v1.2.3", "Runtime v1.2.3", True),
    ("64 GB memory", "64 GiB memory", False),
    ("64 GiB memory", "64 GiB memory", True),
    ("2 MiB", "2 KiB", False), ("2 TiB", "2 TiB", True),
    ("Latency 10 ms", "Latency 900 \u00b5s", False),
    ("Latency 10 ms", "Latency 900 \u03bcs", False),
    ("Latency 900 \u00b5s", "Latency 900 us", True),
    ("Latency 900 \u00b5s", "Latency 900 \u03bcs", True),
    ("1M tokens", "\u22121M tokens", False),
    ("1M tokens", "\uff0d1M tokens", False),
    ("1M tokens", "\u2212 1M tokens", False),
    ("10 ms", "900 XYZ", False), ("64 GB", "3 zbps", False),
    ("Runtime v1.2.3", "Runtime v1.2.3 on 2026-12-15", True),
    ("API documentation https://example.org/test", "See https://example.org/test", True),
    ("python serve.py", "python serve.py with invented.yaml", False),
    ("python serve.py", "python serve.py test settings.json", False),
    ("python serve.py", "python serve.py for --verbose", False),
    ("python serve.py", "Run python serve.py to start the server.", True),
    ("python serve.py", "Run python serve.py. See the instructions.", True),
    ("python serve.py with config.yaml", "python serve.py with config.yaml", True),
    ("python serve.py", "Run python serve.py to start the server --debug.", False),
    ("python serve.py", 'python serve.py "to" start the server.', False),
    ("python serve.py", "python serve.py to start custom.yaml", False),
    ("Latency 64 ms", "Latency 64 ms", True),
    ("-1M tokens", "\uff0d1M tokens", True),
    ("API release", "3 API calls", True),
    ("Latency 64 ms", "Latency -123 xyz", False),
    ("10 ms", "10 ms", True), ("64 GB", "64 GB", True),
    ("Released on 2026-12-15 UTC.", "Released on 2026-12-15 UTC.", True),
    ("Includes 3 REST-compatible APIs.", "Includes 3 REST-compatible APIs.", True),
    ("Capacity: 3 API endpoints.", "Capacity: 3 API endpoints.", True),
    ("Capacity: 3 REST-compatible APIs.", "Capacity: 3 REST-compatible APIs.", True),
    ("Capacity: 3 GB", "Capacity: 3 XYZ.", False),
    ("Latency 64 ms", "Latency 123 XYZ per request", False),
    ("python serve.py", 'Use "python serve.py to start the server.', False),
    ("64 GB", "2026-12-15 UTC. Memory 123 xyz", False),
    ("64 GB", "3 zbps throughput", False),
    ('Use "python serve.py to start the server."', "python serve.py", False),
    ("Use 'python serve.py to start the server.'", "python serve.py", False),
    ("python serve.py", 'Use "python serve.py to start the server."', False),
    ('Use "python serve.py to start the server."', '"python serve.py to start the server."', True),
    ('Use "python serve.py" to start the server.', "python serve.py", True),
    ("Capacity: 3 nodes.", "Capacity: 3 nodes.", True),
    ("Capacity: 3 racks.", "Capacity: 3 racks.", True),
    ("Memory: 3 pages.", "Memory: 3 pages.", True),
    ("Throughput: 3 tasks.", "Throughput: 3 tasks.", True),
    ("Capacity: 1 node.", "Capacity: 1 node.", True),
    ("Capacity: 4 jobs.", "Capacity: 4 jobs.", True),
    ("Throughput: 3 tasks per second.", "Throughput: 3 tasks per second.", True),
    ("Capacity: 3 nodes.", "Capacity: 4 nodes.", False),
    ("Capacity: 3 nodes.", "Capacity: 3 racks.", False),
    ("Throughput: 3 tasks.", "Throughput: 3 tasks per second.", False),
    ("Memory: 3 pages.", "Throughput: 3 pages.", False),
    ("Capacity: 3 nodes.", "Capacity: 3 xyz.", False),
    ("Throughput: 3 tasks.", "Throughput: 3 zbps.", False),
    ("Capacity: 3 Nodes.", "Capacity: 3 Nodes.", True),
    ("Capacity: 3 CPUs.", "Capacity: 3 CPUs.", True),
    ("Capacity: 1 CPU.", "Capacity: 1 CPU.", True),
    ("Capacity: three nodes.", "Capacity: 3 nodes.", True),
    ("Capacity: Three Nodes.", "Capacity: 3 nodes.", True),
    ("Capacity: 3 nodes.", "Capacity: three Nodes.", True),
    ("Capacity: three CPUs.", "Capacity: 3 CPUs.", True),
    ("Memory: zero Pages.", "Memory: 0 pages.", True),
    ("Throughput: five Tasks per second.", "Throughput: 5 tasks/s.", True),
    ("Capacity: 3 nodes.", "Capacity: four nodes.", False),
    ("Capacity: three CPUs.", "Capacity: 4 CPUs.", False),
    ("Capacity: three nodes.", "Capacity: three racks.", False),
    ("Memory: three pages.", "Throughput: three pages.", False),
    ("Throughput: three tasks.", "Throughput: three tasks per second.", False),
    ("Capacity: 3 CPUs.", "Capacity: three XYZ.", False),
    ("Capacity: 3 CPUs.", "Capacity: three zbps.", False),
    ("Capacity: 3 CPUs.", "Capacity: 3CPUs.", False),
    ("API examples", "Three API examples", True),
    ("Capacity of three nodes.", "Capacity: 3 nodes.", True),
    ("Capacity is 3 nodes.", "Capacity of three nodes.", True),
    ("Capacity: 3 nodes.", "Capacity of four nodes.", False),
    ("Capacity of three nodes.", "Capacity of three racks.", False),
    ("Throughput of 3 tasks/s.", "Throughput: three tasks per second.", True),
    ("OpenAI released GPT-5.5 API.", "OpenAI released GPT-5.5 API.", True),
    ("GPT-5.5", "GPT-5.5 SDK", True),
    ("PyTorch version 2.5 SDK", "PyTorch 2.5 SDK", True),
    ("GPT-5.5 API", "GPT-5.6 API", False),
    ("GPT-5.5 API", "GPT-5.5 API with 900 XYZ", False),
    ("GPT-5.5 API", "GPT-5.5 GB", False),
])
def test_grounding_followup(sample_paper, source, claim, expected):
    item = {**sample_paper, "article_text": sample_paper["summary"] + " Documented API. " + source}
    body = dict.fromkeys(summary.SUMMARY_FIELDS, "Documented API")
    body.update(capabilities=claim, release_type="api")
    verified = verify_summary_grounding(body, item)[0]
    with patch.object(summary, "OpenAI"), patch.object(summary, "call_json") as call:
        choice = Mock(finish_reason="stop")
        call.return_value.choices = [choice]
        choice.message.content = json.dumps(body)
        result = summary.summarize_release(item, "fake")
        call.assert_called_once()
    assert (verified, result["grounding_passed"]) == (expected, expected)
