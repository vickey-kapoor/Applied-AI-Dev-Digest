from src.grounding import verify_summary_grounding


def test_parameter_shorthand():
    item = {"article_text": "Llama 3.1 70B is available."}
    for claim in ("Llama 70B model is available.", "Llama 70B", "Llama 3.1 70B"):
        assert verify_summary_grounding({"what_shipped": claim}, item)[0], claim
    for claim in ("Llama 80B model", "Llama 3.2 70B", "Llama80B"):
        assert not verify_summary_grounding({"what_shipped": claim}, item)[0], claim


def test_exact_package_pin():
    claim = {"what_shipped": "vLLM 0.20.0 is available."}
    for pin in ("pip install vllm==0.20.0", "vllm == 0.20.0"):
        assert verify_summary_grounding(claim, {"article_text": pin})[0], pin
    for pin in ("ray==0.20.0", "vllm>=0.20.0", "vllm==0.20.*", "vllm==0.20.0.*",
                "vllm==0.20.0-rc1", "vllm==0.20.1", "vllm==0.20.0.post1"):
        assert not verify_summary_grounding(claim, {"article_text": pin})[0], pin
