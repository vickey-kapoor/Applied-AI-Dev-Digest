"""Prepare a scheduled shadow digest with recorded responses and isolated Redis."""

import argparse
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.collection_schedule import expected_collection_slots
from src.collection_store import _utc
from src.daily_snapshot import _CHICAGO, _LOOKBACK
from src.editorial_selection import Domain, EditorialAssessment
from src.fetchers.blog_adapter import curated_blog_adapters
from src.openai_call import unique_fields
from src.preparation_stage import run_preparation
from src.prepare_snapshot import PreparationEvidence
from src.prepared_brief import DRAFT_FIELDS
from src.shadow_collection import (
    SHADOW_COLLECTION_TIMES,
    SHADOW_NAMESPACE,
    _shadow_environment,
)

_ASSESSMENT_FIELDS = {
    "domain",
    "primary_evidence",
    "substantive",
    "experiment",
    "evidence",
    "project_fit",
}
_VERSION = "shadow-fixture-v1"


def _read_json(path: Path) -> dict:
    value = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields
    )
    if not isinstance(value, dict):
        raise ValueError("Expected an object in shadow input")
    return value


def _read_history(path: Path, namespace: str) -> frozenset[str]:
    data = _read_json(path)
    if (
        set(data) != {"namespace", "delivered_identities"}
        or data["namespace"] != namespace
    ):
        raise ValueError("Shadow history does not match its namespace")
    identities = data["delivered_identities"]
    if not isinstance(identities, list) or any(
        not isinstance(identity, str) or not identity or identity.strip() != identity
        for identity in identities
    ):
        raise ValueError("Invalid shadow delivered identities")
    return frozenset(identities)


class _RecordedResponses:
    """Replay only responses keyed by the exact collected revision."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fixtures: dict | None = None
        self.assessment_calls = 0
        self.draft_calls = 0

    def _record(self, evidence: PreparationEvidence) -> dict:
        if self._fixtures is None:
            self._fixtures = _read_json(self._path)
        record = self._fixtures.get(evidence.revision)
        if not isinstance(record, dict) or not {"assessment"} <= record.keys() <= {
            "assessment",
            "draft",
        }:
            raise ValueError("No matching recorded response for this revision")
        return record

    def assess(
        self, evidence: tuple[PreparationEvidence, ...]
    ) -> list[EditorialAssessment]:
        self.assessment_calls += 1
        results = []
        for item in evidence:
            row = self._record(item)["assessment"]
            if not isinstance(row, dict) or row.keys() != _ASSESSMENT_FIELDS:
                raise ValueError("Invalid recorded editorial assessment")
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
                raise ValueError("Contradictory recorded evidence scores")
            results.append(assessment)
        return results

    def draft(self, evidence: PreparationEvidence) -> dict:
        self.draft_calls += 1
        draft = self._record(evidence).get("draft")
        if not isinstance(draft, dict) or draft.keys() != set(DRAFT_FIELDS):
            raise ValueError("Invalid recorded brief draft")
        return {**draft, "primary_source": evidence.source_url}


@contextmanager
def _shadow_redis() -> Iterator[None]:
    keys = ("KV_REST_API_URL", "KV_REST_API_TOKEN")
    if any(name in os.environ for name in keys):
        raise ValueError(
            "Generic Redis credentials are forbidden in shadow preparation"
        )
    environment = _shadow_environment()
    redis = {name: environment[name] for name in keys}
    os.environ.update(redis)
    try:
        yield
    finally:
        for name in redis:
            os.environ.pop(name, None)


def run_shadow_preparation(
    cutoff: datetime,
    *,
    fixture_file: Path,
    history_file: Path,
    lease_for: timedelta,
    clock: Callable[[], datetime],
) -> dict:
    """Run the ordinary preparation stages with no live model or sender."""
    cutoff = datetime.fromisoformat(_utc(cutoff))
    slots = expected_collection_slots(
        cutoff - _LOOKBACK, cutoff, SHADOW_COLLECTION_TIMES
    )
    history = _read_history(history_file, SHADOW_NAMESPACE)
    responses = _RecordedResponses(fixture_file)
    with _shadow_redis():
        prepared = run_preparation(
            SHADOW_NAMESPACE,
            cutoff,
            collection_slots=slots,
            expected_sources=curated_blog_adapters().keys(),
            policy_version=_VERSION,
            verifier_version=_VERSION,
            lease_for=lease_for,
            clock=clock,
            assess=responses.assess,
            draft=responses.draft,
            read_delivered_identities=lambda _: history,
        )
    return {
        "cutoff": cutoff.astimezone(timezone.utc).isoformat(),
        "status": prepared.status,
        "reason": prepared.reason,
        "snapshot_id": prepared.snapshot_id,
        "expected_slots": len(slots),
        "mock_assessment_calls": responses.assessment_calls,
        "mock_draft_calls": responses.draft_calls,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cutoff",
        required=True,
        help="Chicago cutoff in ISO 8601 with its local UTC offset",
    )
    parser.add_argument(
        "--fixtures",
        required=True,
        type=Path,
        help="JSON mock responses indexed by evidence revision",
    )
    parser.add_argument(
        "--history",
        required=True,
        type=Path,
        help="JSON with shadow namespace and delivered_identities list",
    )
    parser.add_argument("--lease-minutes", required=True, type=int)
    args = parser.parse_args()

    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        cutoff = datetime.fromisoformat(args.cutoff)
        if (
            cutoff.utcoffset() is None
            or cutoff.utcoffset() != cutoff.astimezone(_CHICAGO).utcoffset()
        ):
            raise ValueError("The cutoff must use Chicago's local UTC offset")
        summary = run_shadow_preparation(
            cutoff,
            fixture_file=args.fixtures,
            history_file=args.history,
            lease_for=timedelta(minutes=args.lease_minutes),
            clock=lambda: datetime.now(timezone.utc),
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        summary = {"status": "failed", "reason": "shadow_preparation_unavailable"}
    finally:
        logging.disable(previous_level)
    print(json.dumps(summary, sort_keys=True))
    return 1 if summary["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
