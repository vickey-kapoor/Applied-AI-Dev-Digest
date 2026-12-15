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


def test_memory_prerelease():
    item = {"article_text": "vLLM v0.20.1-rc1 is available for testing."}
    assert verify_summary_grounding({"what_shipped": "vLLM v0.20.1-rc1"}, item)[0]
    for wrong in ("vLLM v0.20.1", "vLLM 0.20.1", "vLLM v0.20.1-rc2", "release 0.20.1"):
        assert not verify_summary_grounding({"what_shipped": wrong}, item)[0]


def test_memory_context_window():
    item = {"article_text": "Claude supports 200K context tokens."}
    assert verify_summary_grounding({"what_shipped": "Claude 200K context tokens."}, item)[0]
    assert not verify_summary_grounding({"what_shipped": "Claude 900K context tokens."}, item)[0]


def test_memory_version_adjective():
    item = {"article_text": "PyTorch 2.5.1"}
    assert verify_summary_grounding({"what_shipped": "PyTorch 2.5.1-based serving."}, item)[0]
    assert not verify_summary_grounding({"what_shipped": "PyTorch 2.5.1-rc1-based serving."}, item)[0]
