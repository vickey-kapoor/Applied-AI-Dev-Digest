"""Offline policy replay with synthetic model decisions, never a live model score."""

import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from openai import OpenAI

from src.editorial_model import assess_editorial_pool
from src.editorial_scope import Exclusion
from src.editorial_selection import Domain, rank_assessed_candidates
from src.openai_call import unique_fields
from src.prepare_snapshot import PreparationEvidence


def evaluate_scope(directory: Path) -> dict[str, dict]:
    seen_ids: set[str] = set()
    seen_text: set[str] = set()
    results = {}
    for section, name in (
        ("regression", "v2_scope_dataset"),
        ("holdout", "v2_scope_holdout"),
    ):
        data = json.loads(
            (directory / f"{name}.json").read_text(encoding="utf-8"),
            object_pairs_hook=unique_fields,
        )
        if data["dataset_name"] != name or data["version"] != 2:
            raise ValueError("Unexpected scope fixture version")
        cases = data["cases"]
        pool = []
        replies = []
        expected = {}
        for index, case in enumerate(cases):
            identifier, source = case["id"], case["source"]
            normalized = " ".join(source.casefold().split())
            if (
                not identifier.strip()
                or not normalized
                or identifier in seen_ids
                or normalized in seen_text
            ):
                raise ValueError("Empty or overlapping scope fixtures")
            seen_ids.add(identifier)
            seen_text.add(normalized)
            revision = sha256(source.encode()).hexdigest()
            pool.append(
                PreparationEvidence(
                    revision,
                    f"https://example.org/{identifier}",
                    datetime(2026, 1, 1, tzinfo=timezone.utc),
                    source,
                    identifier,
                )
            )
            replies.append({**case["assessment"], "index": index})
            expected[revision] = case["expected"]

        client = Mock(spec=OpenAI)
        client.chat = Mock()
        body = json.dumps({"assessments": replies[::-1]})
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=body, refusal=None),
                )
            ],
            usage=None,
        )
        assessed = assess_editorial_pool(client, tuple(pool), v2=True)
        by_id = {e.revision: e.canonical_id for e in pool}
        ranking = rank_assessed_candidates(
            by_id.keys(), assessed, collection_complete=True
        )
        failures = [
            by_id[a.candidate_id]
            for a in assessed
            if (a.rejection_reason or "eligible") != expected[a.candidate_id]
        ]
        if [by_id[revision] for revision in ranking] != data["expected_ranking"]:
            failures.append("ranking")
        domains = {a.domain for a in assessed if not a.rejection_reason}
        exclusions = {a.exclusion for a in assessed if a.exclusion}
        if domains != set(Domain) or exclusions != set(Exclusion):
            failures.append("coverage")
        results[section] = {
            "dataset": name,
            "total_items": len(pool),
            "eligible": sum(not a.rejection_reason for a in assessed),
            "eligible_domains": len(domains),
            "exclusion_types": len(exclusions),
            "failures": failures,
        }
    return results
