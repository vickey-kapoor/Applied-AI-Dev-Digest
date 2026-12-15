"""Ask the configured model to assess a frozen pool of primary evidence."""

import json

from openai import OpenAI

from src.ai_text import (
    UNTRUSTED_DATA_RULE,
    new_block_nonce,
    sanitize_prompt_text,
    untrusted_block,
)
from src.constants import (
    OPENAI_MAX_TOKENS_RANKING,
    OPENAI_MODEL_RANKING,
    OPENAI_REASONING_EFFORT,
)
from src.editorial_selection import Domain, EditorialAssessment
from src.openai_call import call_json, json_schema_format, reply_text, unique_fields
from src.prepare_snapshot import PreparationEvidence


_FIELDS = {
    "index": {"type": "integer"},
    "domain": {
        "type": ["string", "null"],
        "enum": [None, *(domain.value for domain in Domain)],
    },
    "primary_evidence": {"type": "boolean"},
    "substantive": {"type": "boolean"},
    "experiment": {"type": "integer", "enum": [0, 1, 2]},
    "evidence": {"type": "integer", "enum": [0, 1, 2]},
    "project_fit": {"type": "boolean"},
}

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["assessments"],
    "properties": {
        "assessments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": list(_FIELDS),
                "properties": _FIELDS,
            },
        }
    },
}


def assess_editorial_pool(
    client: OpenAI, pool: tuple[PreparationEvidence, ...]
) -> list[EditorialAssessment]:
    """Return exactly one strict editorial assessment per frozen candidate."""
    if not pool:
        return []
    if len({item.revision for item in pool}) != len(pool):
        raise ValueError("The editorial pool contains duplicate evidence revisions")

    excerpts = "\n\n".join(
        f"Candidate {index}\n{sanitize_prompt_text(item.text, 900)}"
        for index, item in enumerate(pool)
    )
    block = untrusted_block("EVIDENCE", excerpts, new_block_nonce())
    prompt = f"""Assess primary-source excerpts for a daily applied AI engineering brief.

Choose one domain per candidate:
- agent-harnesses for tool use, orchestration, or agent execution
- context-memory for context management, retrieval, or memory
- infrastructure for AI infrastructure and distributed systems
- evaluation for evaluations and benchmarking
- reliability for reliability and observability
- inference for inference and performance
- research-tools for practical research and engineering tools
Use null for an out-of-scope candidate.

Mark substantive only when the source documents a technical change or reproducible
finding. Exclude marketing, funding, market news, consumer features, superficial
tutorials, and routine version bumps with no engineering consequence.
Score experiment 0 for absent, 1 for a concrete engineering decision or experiment,
or 2 for a reproducible test with an observable outcome.
Score evidence 0 for no usable primary technical evidence, 1 for documented
mechanism, or 2 for strong, detailed primary support. Set primary_evidence to
true only for evidence scores of 1 or 2. Popularity is irrelevant.
Set project_fit only for a direct fit to Scout, Operon or AI Isolation Research.
Judge every candidate, including weak ones. Assessments are not rankings.

{UNTRUSTED_DATA_RULE}

{block}

Return one JSON object with the assessments array. Include exactly one
assessment per zero-based candidate index and use only these fields:
index, domain, primary_evidence, substantive, experiment, evidence, project_fit.
"""
    response = call_json(
        client,
        model=OPENAI_MODEL_RANKING,
        prompt=prompt,
        max_output_tokens=OPENAI_MAX_TOKENS_RANKING,
        reasoning_effort=OPENAI_REASONING_EFFORT,
        response_format=json_schema_format("editorial_assessments", _SCHEMA),
    )
    content, finish_reason = reply_text(response)
    if finish_reason != "stop" or not content:
        raise ValueError("Editorial assessment did not finish with a complete reply")
    payload = json.loads(content, object_pairs_hook=unique_fields)
    if not isinstance(payload, dict) or payload.keys() != {"assessments"}:
        raise ValueError("Invalid editorial assessment envelope")
    if not isinstance(payload["assessments"], list):
        raise ValueError("Expected a list of editorial assessments")

    by_index: dict[int, EditorialAssessment] = {}
    for row in payload["assessments"]:
        if not isinstance(row, dict) or row.keys() != _FIELDS.keys():
            raise ValueError("Invalid editorial assessment fields")
        index = row["index"]
        if type(index) is not int or not 0 <= index < len(pool) or index in by_index:
            raise ValueError("Invalid or duplicate editorial assessment index")
        item = pool[index]
        assessment = EditorialAssessment(
            candidate_id=item.revision,
            domain=Domain(row["domain"]) if row["domain"] is not None else None,
            primary_evidence=row["primary_evidence"],
            substantive=row["substantive"],
            experiment=row["experiment"],
            evidence=row["evidence"],
            project_fit=row["project_fit"],
            published_at=item.published_at,
        )
        if assessment.primary_evidence != (assessment.evidence > 0):
            raise ValueError("Contradictory editorial evidence scores")
        by_index[index] = assessment
    if len(by_index) != len(pool):
        raise ValueError("Missing editorial assessment")
    return [by_index[index] for index in range(len(pool))]
