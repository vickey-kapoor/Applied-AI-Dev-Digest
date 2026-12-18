"""Opt-in Stage 2. No scheduler, transport or production side effects on import."""

from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from functools import partial

from openai import OpenAI

from src.brief_model import draft_candidate
from src.editorial_model import assess_editorial_pool
from src.editorial_scope import VERSION, VERIFIER_VERSION
from src.preparation_stage import PreparationStageResult, run_preparation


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
) -> PreparationStageResult:
    """Assess a frozen pool, then publish one grounded brief or a quiet day."""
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
        assess=partial(assess_editorial_pool, client, v2=True),
        draft=partial(draft_candidate, client, v2=True),
    )
