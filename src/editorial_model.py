"""Ask the configured model to assess a frozen pool of primary evidence."""

import json
from dataclasses import replace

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
from src.editorial_scope import Exclusion, SCOPE_RULES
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

_V2_FIELDS = {
    **_FIELDS,
    "exclusion": {
        "type": ["string", "null"],
        "enum": [None, *(x.value for x in Exclusion)],
    },
    "support": {"type": "string"},
    "launch": {"type": "string"},
}


LAUNCH_RULE = """
Set launch to the model's name and version, exactly as the excerpt writes them
and with no other words, when the candidate announces a new model that
developers can use right away through an API or as downloadable open weights.
Otherwise, including for an update to an existing model, use an empty string.
"""


def _schema(fields: dict) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["assessments"],
        "properties": {
            "assessments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": list(fields),
                    "properties": fields,
                },
            }
        },
    }


def assess_editorial_pool(
    client: OpenAI,
    pool: tuple[PreparationEvidence, ...],
    *,
    v2: bool = False,
    drop_unverified: bool = False,
) -> list[EditorialAssessment]:
    """Return exactly one strict editorial assessment per frozen candidate.

    An answer whose evidence does not check out raises. With drop_unverified it
    makes only its own candidate ineligible. A malformed reply always raises.
    """
    if not pool:
        return []
    if len({item.revision for item in pool}) != len(pool):
        raise ValueError("The editorial pool contains duplicate evidence revisions")

    fields = _V2_FIELDS if v2 else _FIELDS
    excerpts = [sanitize_prompt_text(item.text, 1800 if v2 else 900) for item in pool]
    if any(not excerpt.strip() for excerpt in excerpts):
        raise ValueError("Missing candidate evidence")
    block = untrusted_block(
        "EVIDENCE",
        json.dumps(
            [
                {"index": index, "excerpt": excerpt}
                for index, excerpt in enumerate(excerpts)
            ],
            ensure_ascii=False,
        ),
        new_block_nonce(),
    )
    prompt = f"""Assess primary-source excerpts for a daily applied AI engineering brief.

Choose one domain per candidate:
- agent-harnesses for tool execution, computer use, planning, orchestration or long-running agents
- context-memory for compression, retrieval, persistent or shared agent memory
- infrastructure for sandboxing, isolation, distributed execution, coordination or scaling
- evaluation for evaluation harnesses, benchmark integrity, regressions or reproducibility
- reliability for failure recovery, grounding, tracing, security or guardrails
- inference for token efficiency, latency, caching, computational efficiency or inference cost
- research-tools for actionable papers, open-source projects or engineering tools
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

{SCOPE_RULES + LAUNCH_RULE if v2 else ""}
{UNTRUSTED_DATA_RULE}

{block}

Return one JSON object with the assessments array. Include exactly one
assessment per zero-based candidate index and use only these fields:
{", ".join(fields)}.
"""
    response = call_json(
        client,
        model=OPENAI_MODEL_RANKING,
        prompt=prompt,
        max_output_tokens=OPENAI_MAX_TOKENS_RANKING,
        reasoning_effort=OPENAI_REASONING_EFFORT,
        response_format=json_schema_format(
            "editorial_assessments_v2" if v2 else "editorial_assessments",
            _schema(fields),
        ),
    )
    if v2 and (
        len(response.choices) != 1
        or getattr(response.choices[0].message, "refusal", None)
    ):
        raise ValueError("Expected one non-refused reply")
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
        if not isinstance(row, dict) or row.keys() | {"launch"} != fields.keys() | {
            "launch"
        }:
            raise ValueError("Invalid editorial assessment fields")
        # Replies recorded before launches were named leave it out.
        launch = row.get("launch", "")
        if not isinstance(launch, str) or ("launch" in row and not v2):
            raise ValueError("Invalid launch name")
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
            exclusion=Exclusion(row["exclusion"])
            if v2 and row["exclusion"] is not None
            else None,
            launch=" ".join(launch.split())[:80],
        )
        problem = ""
        if assessment.primary_evidence != (assessment.evidence > 0):
            problem = "Contradictory editorial evidence scores"
        if v2:
            support = row["support"]
            if (
                not isinstance(support, str)
                or (
                    assessment.primary_evidence
                    and (
                        len(support.split()) < 4
                        or support not in excerpts[index]
                        or support not in item.text
                    )
                )
                or (not assessment.primary_evidence and support != "")
            ):
                problem = problem or "Unverified assessment support"
        if problem and not drop_unverified:
            raise ValueError(problem)
        if problem:
            assessment = replace(assessment, unverified=True)
        by_index[index] = assessment
    if len(by_index) != len(pool):
        raise ValueError("Missing editorial assessment")
    return [by_index[index] for index in range(len(pool))]
