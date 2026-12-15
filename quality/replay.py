"""Executed explicitly, even on revisions that predate the version tests."""
from src.grounding import verify_summary_grounding


def test_memory_model_identity():
    item = {"article_text": "GPT-5.4 supports tool calling."}
    assert verify_summary_grounding({"what_shipped": "GPT-5.4"}, item)[0]
    assert not verify_summary_grounding({"what_shipped": "GPT-5.5"}, item)[0]


def test_memory_release_paraphrase():
    item = {"article_text": "PyTorch 2.5"}
    assert verify_summary_grounding({"what_shipped": "PyTorch version 2.5"}, item)[0]
    assert not verify_summary_grounding({"what_shipped": "Ray version 2.5"}, item)[0]
