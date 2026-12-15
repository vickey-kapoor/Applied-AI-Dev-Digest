"""Draft one engineering brief from a single ranked evidence revision."""

import json

from openai import OpenAI

from src.ai_text import (
    UNTRUSTED_DATA_RULE,
    new_block_nonce,
    sanitize_prompt_text,
    untrusted_block,
)
from src.constants import (
    OPENAI_MAX_TOKENS_BUNDLE,
    OPENAI_MODEL_SUMMARY,
    OPENAI_REASONING_EFFORT,
)
from src.openai_call import call_json, json_schema_format, reply_text, unique_fields
from src.prepare_snapshot import PreparationEvidence
from src.prepared_brief import DRAFT_FIELDS


_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": list(DRAFT_FIELDS),
    "properties": {field: {"type": "string"} for field in DRAFT_FIELDS},
}


def draft_candidate(client: OpenAI, source: PreparationEvidence) -> dict[str, str]:
    """Draft six narrative fields and attach the source URL in trusted code."""
    excerpt = sanitize_prompt_text(source.text, 8_000)
    if not excerpt.strip():
        raise ValueError("Cannot draft without source evidence")
    block = untrusted_block("EVIDENCE", excerpt, new_block_nonce())

    prompt = f"""Draft a brief for an applied AI engineer about one development.

Return a JSON object with exactly these text fields:
- what_changed: identify the specific substantive change or documented finding.
- how_it_works: explain the mechanism with enough detail to evaluate it.
- architecture: describe the components or interactions that matter.
- why_it_matters: specify the practical engineering implication.
- limitations: describe relevant constraints or trade-offs.
- experiment: propose a runnable comparison, with observations and a condition
  for rejecting the idea when the evidence supports specifying one. Describe a
  future test. Never imply that the reader already ran it.

Keep numbers, units, commands, arguments, and qualifications faithful to
the evidence. Do not invent URLs, dependencies, measurements, or experience.
Use "Not stated." for an unsupported field. Missing mechanism or practical
implication will cause the draft to be rejected by the verifier.

{UNTRUSTED_DATA_RULE}

{block}
"""
    response = call_json(
        client,
        model=OPENAI_MODEL_SUMMARY,
        prompt=prompt,
        max_output_tokens=OPENAI_MAX_TOKENS_BUNDLE,
        reasoning_effort=OPENAI_REASONING_EFFORT,
        response_format=json_schema_format("engineering_brief", _SCHEMA),
    )
    content, finish_reason = reply_text(response)
    if finish_reason != "stop" or not content:
        raise ValueError("Brief drafting did not finish with a complete reply")
    draft = json.loads(content, object_pairs_hook=unique_fields)
    if not isinstance(draft, dict) or draft.keys() != set(DRAFT_FIELDS):
        raise ValueError("Invalid engineering brief fields")
    if any(not isinstance(value, str) or not value.strip() for value in draft.values()):
        raise ValueError("Every draft field must contain text")
    return {**draft, "primary_source": source.source_url}
