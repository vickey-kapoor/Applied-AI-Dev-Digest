"""Opt-in live OpenAI shadow reviewer writing to the isolated cloud inbox.

Runs strictly under DELIVERY_DRY_RUN=true with zero Telegram or production Redis
access, bounded candidate/draft caps, and redacted token-usage reporting.
"""

from collections.abc import Callable, Mapping
from datetime import datetime, time, timezone
import json
import logging
import os
import re
from types import SimpleNamespace
from typing import Any, cast

from openai import OpenAI

from src import constants
from src.brief_model import draft_candidate
from src.cloud_inputs import LEDGER, _history, key as cloud_key
from src.collect_digest import collection_run_id
from src.collection_runner import SourceAdapter, read_run
from src.collection_schedule import expected_collection_slots
from src.collection_store import _utc, read_revision
from src.daily_snapshot import _LOOKBACK
from src.editorial_model import assess_editorial_pool
from src.editorial_scope import BRIEF_NAMES
from src.fetchers.blog_adapter import curated_blog_adapters
from src.kv_client import kv_set_if_absent
from src.openai_call import _int_or_none, unique_fields
from src.phase4_schedule import CLOUD_LAST, CLOUD_START, CT, TIMES, instant
from src.preparation_stage import _manifests
from src.prepare_snapshot import PreparationEvidence, decode_evidence
from src.prepared_brief import DRAFT_FIELDS
from src.shadow_collection import SHADOW_NAMESPACE as NS
from src.shadow_delivery_cli import _ShadowReader
from src.shadow_preparation import _shadow_redis
from src.shadow_redis_readiness import SHADOW_IDENTITY_KEY

REPO = "vickey-kapoor/Applied-AI-Dev-Digest"
INBOX_TTL_SECONDS = 86_400
MAX_INBOX_BYTES = 512_000
ASSESS_BATCH_SIZE = 10
MAX_LIVE_CANDIDATES = 60
MAX_LIVE_DRAFTS = 12
_FORBIDDEN_ENV = (
    "SHADOW_KV_REST_READ_ONLY_TOKEN",
    "KV_REST_API_URL",
    "KV_REST_API_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)


class _RecordingClient:
    """Wrap an OpenAI client to capture validated JSON replies and token usage."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.last_content: str = ""
        self.calls: int = 0
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.total_tokens: int = 0
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create),
        )

    def _create(self, **kwargs: Any) -> Any:
        response = self._inner.chat.completions.create(**kwargs)
        self.calls += 1
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.prompt_tokens += (
                _int_or_none(getattr(usage, "prompt_tokens", None)) or 0
            )
            self.completion_tokens += (
                _int_or_none(getattr(usage, "completion_tokens", None)) or 0
            )
            self.total_tokens += _int_or_none(getattr(usage, "total_tokens", None)) or 0
        try:
            content = response.choices[0].message.content
        except (AttributeError, IndexError, TypeError):
            content = ""
        self.last_content = content if isinstance(content, str) else ""
        return response


def _reader() -> _ShadowReader:
    env = os.environ
    endpoint = env["SHADOW_KV_REST_API_URL"]
    token = env["SHADOW_KV_REST_API_TOKEN"].strip()
    if (
        any(name in env for name in _FORBIDDEN_ENV)
        or not token
        or not re.fullmatch(r"https://[a-z0-9-]+[.]upstash[.]io", endpoint)
    ):
        raise ValueError("Invalid shadow live-review environment")
    reader = _ShadowReader(endpoint, token)
    marker = env["SHADOW_REDIS_EXPECTED_IDENTITY"].strip()
    if not marker or reader._raw(SHADOW_IDENTITY_KEY) != marker:
        raise ValueError("Unknown shadow store")
    return reader


def _collect_pool(
    cutoff: datetime,
    *,
    adapters: Mapping[str, SourceAdapter] | None = None,
) -> tuple[list[PreparationEvidence], dict[str, str]]:
    cutoff_utc = datetime.fromisoformat(_utc(cutoff))
    slots = expected_collection_slots(
        cutoff_utc - _LOOKBACK, cutoff_utc, TIMES["collect"]
    )
    if read_run(NS, collection_run_id(slots[-1])) is None:
        raise ValueError("Latest pre-cutoff collection sweep is still pending")
    if adapters is None and os.environ.get("PHASE4_SOURCE_PROFILE"):
        from src import phase4_profile

        if phase4_profile.expanded():
            adapters = phase4_profile.adapters()
    expected_sources = tuple(
        sorted(curated_blog_adapters() if adapters is None else adapters)
    )
    if not expected_sources:
        raise ValueError("Collection source registry is empty")
    coverage = dict.fromkeys(expected_sources, "pending")
    latest_runs: dict[str, tuple[datetime, str]] = {}
    observations: dict[str, datetime] = {}

    for manifest in _manifests(NS, slots, cutoff_utc, expected_sources):
        started_at = datetime.fromisoformat(
            _utc(datetime.fromisoformat(manifest["run"]["started_at"]))
        )
        for source in expected_sources:
            result = manifest["observations"].get(source)
            status = "pending"
            if result is not None:
                observed_at = datetime.fromisoformat(result["observed_at"])
                if observed_at.utcoffset() is None or observed_at < started_at:
                    raise ValueError("Invalid collection observation time")
                if observed_at <= cutoff_utc:
                    status = result["status"]
                    if status == "confirmed":
                        for revision in result["revision_ids"]:
                            observations[revision] = min(
                                observations.get(revision, observed_at), observed_at
                            )
            latest = latest_runs.get(source)
            if latest is None or started_at >= latest[0]:
                latest_runs[source] = (started_at, status)

    for source, (_, status) in latest_runs.items():
        coverage[source] = status

    pool: list[PreparationEvidence] = []
    for revision in sorted(observations):
        record = read_revision(NS, revision)
        evidence = decode_evidence(revision, record)
        if cutoff_utc - _LOOKBACK <= evidence.published_at <= cutoff_utc:
            pool.append(evidence)
    return pool, coverage


def _default_client_factory(api_key: str) -> Any:
    return OpenAI(api_key=api_key, max_retries=1, timeout=60.0)


def _check_deadline(clock: Callable[[], datetime], deadline: datetime) -> None:
    if clock() >= deadline:
        raise ValueError("Live review finished after inbox deadline")


def _assess_and_draft(
    client: Any,
    pool: list[PreparationEvidence],
    *,
    clock: Callable[[], datetime],
    deadline: datetime,
) -> tuple[dict[str, dict[str, dict[str, Any]]], int, int, int, dict[str, int]]:
    recorder = _RecordingClient(client)
    assessments_by_rev: dict[str, dict[str, Any]] = {}
    eligible_items: list[PreparationEvidence] = []
    assessment_calls = 0

    for offset in range(0, len(pool), ASSESS_BATCH_SIZE):
        _check_deadline(clock, deadline)
        batch = tuple(pool[offset : offset + ASSESS_BATCH_SIZE])
        before = recorder.calls
        judgments = assess_editorial_pool(cast(OpenAI, recorder), batch, v2=True)
        assessment_calls += recorder.calls - before
        raw_rows = json.loads(recorder.last_content, object_pairs_hook=unique_fields)[
            "assessments"
        ]
        by_index = {row["index"]: row for row in raw_rows}
        for idx, (item, judgment) in enumerate(zip(batch, judgments, strict=True)):
            assessments_by_rev[item.revision] = dict(by_index[idx])
            if not judgment.rejection_reason:
                eligible_items.append(item)

    if len(eligible_items) > MAX_LIVE_DRAFTS:
        raise ValueError("Eligible candidates exceed live shadow draft cap")

    drafts_by_rev: dict[str, dict[str, str]] = {}
    draft_calls = 0
    estimated_bytes = len(
        json.dumps(assessments_by_rev, allow_nan=False).encode("utf-8")
    )
    for item in eligible_items:
        _check_deadline(clock, deadline)
        if estimated_bytes > MAX_INBOX_BYTES:
            raise ValueError("Live shadow responses exceed inbox size limit")
        before = recorder.calls
        drafted = draft_candidate(cast(OpenAI, recorder), item, v2=True)
        draft_calls += recorder.calls - before
        draft_payload = {BRIEF_NAMES[field]: drafted[field] for field in DRAFT_FIELDS}
        estimated_bytes += len(
            json.dumps(draft_payload, allow_nan=False).encode("utf-8")
        )
        drafts_by_rev[item.revision] = draft_payload

    responses = {
        item.revision: {
            "assessment": assessments_by_rev[item.revision],
            "draft": drafts_by_rev.get(item.revision, {}),
        }
        for item in pool
    }
    usage = {
        "prompt_tokens": recorder.prompt_tokens,
        "completion_tokens": recorder.completion_tokens,
        "total_tokens": recorder.total_tokens,
    }
    return responses, len(eligible_items), assessment_calls, draft_calls, usage


def run_live_review(
    clock: Callable[[], datetime],
    *,
    client_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Generate and publish one shadow inbox packet using live OpenAI models."""
    env = os.environ
    api_key = env.get("OPENAI_API_KEY", "").strip()
    if (
        env.get("PHASE4_SOURCE_PROFILE")
        or env.get("GITHUB_REPOSITORY") != REPO
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("GITHUB_EVENT_NAME") not in ("schedule", "workflow_dispatch")
        or env.get("DELIVERY_DRY_RUN") != "true"
        or env.get("PHASE4_SHADOW_ENABLED") != "true"
        or env.get("PHASE4_LIVE_OPENAI_ENABLED") != "true"
        or env.get("PHASE4_OPERATOR") not in ("cloud", "verify")
        or env.get("PHASE4_START_DATE") != str(CLOUD_START)
        or not api_key
    ):
        raise ValueError("Live shadow OpenAI review is disabled or misconfigured")

    now = clock()
    if now.utcoffset() is None:
        raise ValueError("Clock must return a timezone-aware datetime")
    day = now.astimezone(CT).date()
    if not CLOUD_START <= day <= CLOUD_LAST:
        return {"status": "inactive"}
    deadline = instant(day, time(4, 50))
    if not instant(day, time(4, 30)) <= now < deadline:
        raise ValueError("Outside live review window")

    reader = _reader()
    if (
        reader._raw(cloud_key(day, "inbox")) is not None
        or reader._raw(cloud_key(day, "sealed")) is not None
    ):
        return {"status": "existing", "day": str(day)}

    # Validate prior delivery ledger before spending any model tokens.
    _history(LEDGER.read_bytes(), day)

    cutoff = instant(day, time(5))
    with _shadow_redis():
        pool, coverage = _collect_pool(cutoff)

    if set(coverage.values()) != {"confirmed"}:
        raise ValueError("Cannot publish inbox with incomplete coverage")

    if pool:
        if len(pool) > MAX_LIVE_CANDIDATES:
            raise ValueError("Candidate pool exceeds live shadow cap")
        factory = client_factory or _default_client_factory
        responses, eligible, assessment_calls, draft_calls, usage = _assess_and_draft(
            factory(api_key), pool, clock=clock, deadline=deadline
        )
    else:
        responses = {}
        eligible = 0
        assessment_calls = 0
        draft_calls = 0
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    _check_deadline(clock, deadline)

    packet = {
        "namespace": NS,
        "day": str(day),
        "delivery": "pending",
        "responses": responses,
    }
    if len(json.dumps(packet, allow_nan=False).encode("utf-8")) > MAX_INBOX_BYTES:
        raise ValueError("Serialized cloud inbox packet exceeds size limit")
    with _shadow_redis():
        published = kv_set_if_absent(cloud_key(day, "inbox"), packet, INBOX_TTL_SECONDS)
    if not published:
        raise ValueError("Conflicting cloud inbox")

    return {
        "status": "published",
        "day": str(day),
        "revisions": len(pool),
        "eligible": eligible,
        "assessment_calls": assessment_calls,
        "draft_calls": draft_calls,
        "models": {
            "ranking": constants.OPENAI_MODEL_RANKING,
            "summary": constants.OPENAI_MODEL_SUMMARY,
        },
        "usage": usage,
        "coverage": coverage,
    }


def main() -> int:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = run_live_review(lambda: datetime.now(timezone.utc))
    except Exception:
        report = {"status": "unavailable"}
    finally:
        logging.disable(previous)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] in ("inactive", "existing", "published") else 1


if __name__ == "__main__":
    raise SystemExit(main())
