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
from src.failure_notes import note
from src.openai_call import call_json, json_schema_format, reply_text, unique_fields
from src.prepare_snapshot import PreparationEvidence
from src.editorial_scope import BRIEF_NAMES
from src.prepared_brief import (
    DRAFT_FIELDS,
    MAX_BRIEF_WORDS,
    TARGET_WORDS,
    OverlongBriefError,
    render_brief,
)

# Asked of a rewrite. Labels and the link add about 20 words to the fields.
REWRITE_WORDS = 200
# A draft past twice the limit ignored the request altogether. It fails at once.
_MOST_WORDS_TO_REWRITE = 2 * MAX_BRIEF_WORDS
_DRAFT_CHARS = 8_000


def _overrun(draft: dict[str, str]) -> OverlongBriefError | None:
    """Return why this draft is too long to send, if a rewrite could fix it."""
    try:
        render_brief({field: value.strip() for field, value in draft.items()})
    except OverlongBriefError as error:
        return error if error.words <= _MOST_WORDS_TO_REWRITE else None
    return None


def draft_candidate(
    client: OpenAI,
    source: PreparationEvidence,
    *,
    v2: bool = False,
    shorten: bool = False,
) -> dict[str, str]:
    """Draft six narrative fields and attach the source URL in trusted code.

    With `shorten`, a draft too long to send goes back to the model once, with
    its word count. That is one more paid request. The caller checks the reply's
    facts and length as it would a first draft, and nothing here cuts text.
    """
    excerpt = sanitize_prompt_text(source.text, 8_000)
    if not excerpt.strip():
        raise ValueError("Cannot draft without source evidence")
    nonce = new_block_nonce()
    block = untrusted_block("EVIDENCE", excerpt, nonce)

    fields = {key: BRIEF_NAMES[key] if v2 else key for key in DRAFT_FIELDS}
    prompt = f"""Draft a brief for an applied AI engineer about one development.

Return a JSON object with exactly these text fields:
- what_changed: identify the specific substantive change or documented finding.
- how_it_works: explain the mechanism with enough detail to evaluate it.
- {fields["architecture"]}: describe the components or interactions that matter.
- why_it_matters: specify the practical engineering implication.
- limitations: describe relevant constraints or trade-offs.
- {fields["experiment"]}: propose a runnable comparison, with observations and a condition
  for rejecting the idea when the evidence supports specifying one. Describe a
  future test. Never imply that the reader already ran it.

Write {TARGET_WORDS[0]} to {TARGET_WORDS[1]} words across all fields, fewer when the evidence is thin.
A brief over {MAX_BRIEF_WORDS} words is rejected, not shortened.

Keep numbers, units, commands, arguments, and qualifications faithful to
the evidence. Do not invent URLs, dependencies, measurements, or experience.
Use "Not stated." for an unsupported field. Missing mechanism or practical
implication will cause the draft to be rejected by the verifier.

{UNTRUSTED_DATA_RULE}

{block}
"""
    draft = _request_draft(client, source, prompt, fields, v2=v2)
    overrun = _overrun(draft) if shorten else None
    if overrun is None:
        return draft
    note(overrun, "First draft, sent back to be shortened")
    earlier = json.dumps(
        {name: draft[key] for key, name in fields.items()}, ensure_ascii=False
    )
    draft_block = untrusted_block(
        "DRAFT", sanitize_prompt_text(earlier, _DRAFT_CHARS), nonce
    )
    return _request_draft(
        client,
        source,
        f"""{prompt}
A first draft of this brief was rejected for its length. With its section labels
and link it has {overrun.words} words. The draft is in the block below. It was
generated from the evidence, so the rule above covers it too.

{draft_block}

Write the brief again in the same JSON format, in at most {REWRITE_WORDS} words across all
fields. Count them before you reply. Keep the most important facts and drop whole
details rather than the qualifications of those you keep. Add nothing that the
evidence does not state.
""",
        fields,
        v2=v2,
    )


def _request_draft(
    client: OpenAI,
    source: PreparationEvidence,
    prompt: str,
    fields: dict[str, str],
    *,
    v2: bool,
) -> dict[str, str]:
    """Send one drafting request and return its validated fields."""
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": list(fields.values()),
        "properties": {name: {"type": "string"} for name in fields.values()},
    }
    response = call_json(
        client,
        model=OPENAI_MODEL_SUMMARY,
        prompt=prompt,
        max_output_tokens=OPENAI_MAX_TOKENS_BUNDLE,
        reasoning_effort=OPENAI_REASONING_EFFORT,
        response_format=json_schema_format(
            "engineering_brief_v2" if v2 else "engineering_brief", schema
        ),
    )
    if v2 and (
        len(response.choices) != 1
        or getattr(response.choices[0].message, "refusal", None)
    ):
        raise ValueError("Expected one non-refused reply")
    content, finish_reason = reply_text(response)
    if finish_reason != "stop" or not content:
        raise ValueError("Brief drafting did not finish with a complete reply")
    draft = json.loads(content, object_pairs_hook=unique_fields)
    if not isinstance(draft, dict) or draft.keys() != set(fields.values()):
        raise ValueError("Invalid engineering brief fields")
    if any(not isinstance(value, str) or not value.strip() for value in draft.values()):
        raise ValueError("Every draft field must contain text")
    return {
        **{key: draft[name] for key, name in fields.items()},
        "primary_source": source.source_url,
    }
