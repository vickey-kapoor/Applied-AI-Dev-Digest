"""Versioned editorial policy shared by assessment, preparation and offline replay."""

from enum import Enum

VERSION = "v2_scope"
VERIFIER_VERSION = "v2_scope_artifacts_v1"


class Exclusion(str, Enum):
    MODEL = "generic-model"
    BUSINESS = "market-business"
    CONSUMER = "consumer"
    MARKETING = "marketing"
    TUTORIAL = "beginner-tutorial"
    BUMP = "routine-bump"
    BENCHMARK = "unsupported-benchmark"


EXCLUSIONS = {
    Exclusion.MODEL: "Model announcement with neither documented developer access now nor a documented engineering capability, technique or actionable experiment.",
    Exclusion.BUSINESS: "Market trends, funding, valuations, acquisitions or partnerships.",
    Exclusion.CONSUMER: "Consumer AI features without a developer-facing change.",
    Exclusion.MARKETING: "Marketing or promotional claims without a substantive technical contribution.",
    Exclusion.TUTORIAL: "Superficial beginner tutorial without a new reproducible technique.",
    Exclusion.BUMP: "Routine SDK or library bump with no capability or performance change.",
    Exclusion.BENCHMARK: "Unsubstantiated benchmark claim without supporting method or evidence.",
}

SCOPE_RULES = (
    """
For each item set exclusion to one of the following codes when it applies.
An exclusion always vetoes selection, even for an otherwise relevant domain.
Judge the actual contribution. Incidental mentions of a business event,
a model version or a performance claim do not by themselves disqualify a
separate documented engineering contribution.
"""
    + "\n".join(f"- {key.value}: {rule}" for key, rule in EXCLUSIONS.items())
    + """
Otherwise set exclusion to null. A model launch qualifies by itself when the
source documents that developers can use the model right away, through an API
or as downloadable open weights. Treat that launch as substantive, use
research-tools if no other domain fits, and score its experiment at least 1,
because developers can compare it with the model they use now. A waitlist, a
future date, a consumer app or subscription, or an unspecified claim of
availability is not developer access. Without that access, a launch needs
primary evidence of a specific implementable capability, technique or
experiment. A benchmark
needs a documented method, test setup or reproducibility artifacts.
Use null domain for unrelated material. Never treat buzzwords as evidence.
For a positive evidence score, copy one continuous technical passage of
at least four words verbatim from that candidate into support. Use an empty
string for zero evidence. Do not take support from another candidate.
"""
)

# The archive and Telegram formatter use the original short internal keys.
BRIEF_NAMES = {
    "what_changed": "what_changed",
    "how_it_works": "how_it_works",
    "architecture": "architecture_mechanism",
    "why_it_matters": "why_it_matters",
    "limitations": "limitations",
    "experiment": "practical_experiment",
    "primary_source": "verified_primary_source",
}
