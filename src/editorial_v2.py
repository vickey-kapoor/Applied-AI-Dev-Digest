"""Opt-in Stage 2. No scheduler, transport or production side effects on import."""

import os
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from functools import partial

from openai import OpenAI

from src.brief_model import draft_candidate
from src.editorial_model import assess_editorial_pool
from src.editorial_scope import VERIFIER_VERSION, VERSION
from src.editorial_selection import EditorialAssessment
from src.model_budget import ModelBudget
from src.preparation_stage import PreparationStageResult, run_preparation
from src.prepare_snapshot import PreparationEvidence

# The daily spending cap: paid assessments per attempt. Raising it needs owner
# approval. See "Assessment limit" in docs/EDITORIAL_V2.md.
ASSESSMENT_LIMIT = 25
# Shadow runs averaged at most 760 output tokens per candidate with every draft
# token counted, so a full batch stays inside the 16,000-token reply ceiling.
ASSESSMENT_BATCH_SIZE = 15


def assess_in_batches(
    client: OpenAI, pool: tuple[PreparationEvidence, ...]
) -> list[EditorialAssessment]:
    """Assess the whole pool or raise. One bad reply fails every batch."""
    assessments: list[EditorialAssessment] = []
    for start in range(0, len(pool), ASSESSMENT_BATCH_SIZE):
        batch = pool[start : start + ASSESSMENT_BATCH_SIZE]
        assessments += assess_editorial_pool(client, batch, v2=True)
    return assessments


def run_editorial_preparation(
    namespace: str,
    cutoff: datetime,
    *,
    client: OpenAI,
    collection_slots: Iterable[datetime],
    expected_sources: Collection[str],
    clock: Callable[[], datetime],
    read_delivered_identities: Callable[[str], Collection[str]],
    lease_for: timedelta = timedelta(minutes=10),
    require_budget: bool = False,
) -> PreparationStageResult:
    """Assess a frozen pool, then publish one grounded brief or a quiet day.

    Production callers must pass `require_budget=True`, which meters any client:
    nothing is spent without configured daily and monthly budgets. Without it, a
    client is still metered whenever a paid call is possible. Only a stand-in in
    an environment without an API key, as in offline tests, runs unmetered.
    """
    metered = (
        require_budget
        or isinstance(client, OpenAI)
        or bool(os.environ.get("OPENAI_API_KEY"))
    )
    # Test doubles subclass the client and may replay another day. The client
    # itself is billed today, whatever cutoff a caller prepares for.
    billed = type(client) is OpenAI
    budget = ModelBudget(clock, billed=billed) if metered else None
    assessor = client if budget is None else budget.client(client, "assessment")
    drafter = client if budget is None else budget.client(client, "draft")
    return run_preparation(
        namespace,
        cutoff,
        collection_slots=collection_slots,
        expected_sources=expected_sources,
        policy_version=VERSION,
        verifier_version=VERIFIER_VERSION,
        lease_for=lease_for,
        clock=clock,
        read_delivered_identities=read_delivered_identities,
        assess=partial(assess_in_batches, assessor),
        draft=partial(draft_candidate, drafter, v2=True),
        assessment_limit=ASSESSMENT_LIMIT,
        read_usage=None if budget is None else budget.usage,
    )
