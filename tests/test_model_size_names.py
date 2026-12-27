"""A size inside a model name is part of the name, not the end of a range."""

import pytest

from src.grounding import verify_summary_grounding


def check(claim, source):
    return verify_summary_grounding({"what_shipped": claim}, {"article_text": source})


@pytest.mark.parametrize(
    "text",
    [
        "Qwen3.8-27B is available with open weights.",
        "LFM3-1.7B generates 178 tokens per second.",
        "Qwen4-35B-A3B uses 21% fewer output tokens.",
        "Gemma-3-12B is available with open weights.",
        "LFM3-1.7B-DFlash2 cuts latency by 20%.",
        "Llama 4 8B is available with open weights.",
    ],
)
def test_a_sentence_supports_its_own_sized_model_name(text):
    assert check(text, text) == (True, [])


@pytest.mark.parametrize(
    "claim",
    [
        "Qwen4-35B is available.",
        "Qwen4 35B is available.",
        "The 35B model is available.",
    ],
)
def test_a_shorter_form_of_a_sized_name_is_supported(claim):
    assert check(claim, "Qwen4-35B-A3B is available.") == (True, [])


@pytest.mark.parametrize(
    "claim",
    [
        "LFM4-1.7B is available.",
        "LFM3-2.6B is available.",
        "LFM3-1.7B-DFlash3 is available.",
        "OLM3-1.7B is available.",
    ],
)
def test_a_different_sized_name_is_rejected(claim):
    source = (
        "LFM3-1.7B-DFlash2 and LFM4 are available. Another model has 2.6B parameters."
    )
    assert not check(claim, source)[0]


@pytest.mark.parametrize(
    "text", ["Runs 3-7B models.", "Has 10-27B parameters.", "Runs 3 to 7B models."]
)
def test_a_real_range_stays_ambiguous(text):
    assert check(text, text) == (False, ["ambiguous_quantity"])


def test_a_sized_name_does_not_settle_an_ambiguous_measurement():
    text = "LFM3-1.7B: 20 ms latency 30 GB."
    assert check(text, text) == (False, ["ambiguous_quantity"])
