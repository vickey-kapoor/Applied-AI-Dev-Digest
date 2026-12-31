"""Opt-in Stage 2. No scheduler, transport or production side effects on import."""

import os
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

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
# A request started later than this would probably be paid for and then lost.
SHORTEST_REQUEST_SECONDS = 60.0


def assess_in_batches(
    client: OpenAI, pool: tuple[PreparationEvidence, ...]
) -> list[EditorialAssessment]:
    """Assess the whole pool or raise. One malformed reply fails every batch.

    A bad quote or contradictory scores exclude only the story they belong to.
    """
    assessments: list[EditorialAssessment] = []
    for start in range(0, len(pool), ASSESSMENT_BATCH_SIZE):
        batch = pool[start : start + ASSESSMENT_BATCH_SIZE]
        assessments += assess_editorial_pool(
            client, batch, v2=True, drop_unverified=True
        )
    return assessments


class DeadlineError(RuntimeError):
    """Too little time is left for a paid reply to still be used."""


def _within(
    client: Any, clock: Callable[[], datetime], deadline: datetime, longest: float
) -> Any:
    """Refuse a request, before its cost is reserved, once it would be too late."""

    def create(**request: Any) -> Any:
        remaining = (deadline - clock()).total_seconds()
        if remaining < SHORTEST_REQUEST_SECONDS:
            raise DeadlineError("The preparation lease ends too soon")
        return client.chat.completions.create(
            **request, timeout=min(longest, remaining)
        )

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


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
    request_timeout: float | None = None,
    code_commit: str | None = None,
) -> PreparationStageResult:
    """Assess a frozen pool, then publish one grounded brief or a quiet day.

    Production callers must pass `require_budget=True`, which meters any client:
    nothing is spent without configured daily and monthly budgets. Without it, a
    client is still metered whenever a paid call is possible. Only a stand-in in
    an environment without an API key, as in offline tests, runs unmetered.

    A request timeout also ends paid work with the lease, because a later result
    is refused.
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
    if request_timeout is not None:
        # The lease starts later than this, so it never ends before the deadline.
        deadline = clock() + lease_for
        assessor = _within(assessor, clock, deadline, request_timeout)
        drafter = _within(drafter, clock, deadline, request_timeout)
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
        draft=partial(draft_candidate, drafter, v2=True, shorten=True),
        assessment_limit=ASSESSMENT_LIMIT,
        read_usage=None if budget is None else budget.usage,
        code_commit=code_commit,
    )
