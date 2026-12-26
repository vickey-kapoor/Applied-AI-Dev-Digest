"""Wire prepared delivery to a durable pre-request intent and archive queue."""

from collections.abc import Callable
from datetime import date, datetime, time

from src.collection_store import read_revision
from src.delivery_audit import DeliveryAuditEvent, EventType
from src.delivery_intent import (
    DeliveryIntent,
    IntentResult,
    begin_delivery_intent,
    read_delivery_intent,
)
from src.delivery_preflight import DeliveryRefusal, PreparedDelivery
from src.pending_archive import enqueue_archive_event
from src.prepared_delivery import (
    AttemptOutcome,
    DeliveryHistory,
    DeliveryResult,
    DeliveryStop,
    Outcome,
    Transport,
    deliver_prepared,
)

_EVENTS: dict[Outcome, EventType] = {
    Outcome.DELIVERED: "delivered",
    Outcome.AMBIGUOUS: "ambiguous_delivery",
    Outcome.PROVEN_NON_DELIVERY: "proven_non_delivery",
}


def deliver_with_intent(
    namespace: str,
    *,
    trusted_invocation: bool,
    verifier_version: str,
    opens_at: time,
    closes_at: time,
    clock: Callable[[], datetime],
    read_history: Callable[[date, DeliveryIntent | None], DeliveryHistory],
    transport: Transport,
    authorize: Callable[[], bool] | None = None,
) -> DeliveryResult | DeliveryStop | DeliveryRefusal:
    """Run a prepared delivery with a durable intent and a guarded transport.

    The history reader checks terminal events and unresolved attempts. It may
    disregard only the exact pending intent supplied by this invocation. The
    transport must use the supplied guard before each request. Archive writes
    here queue metadata only. Git reconciliation runs separately.
    """
    intent = None

    def history(day: date) -> DeliveryHistory:
        existing = read_delivery_intent(namespace, day)
        if existing is None:
            if intent is not None:
                # The currently owned fence has disappeared.
                return DeliveryHistory.UNRESOLVED
            return read_history(day, None)
        if existing == (intent, None):
            return read_history(day, intent)
        return (
            DeliveryHistory.UNRESOLVED
            if existing[1] is None
            else DeliveryHistory.TERMINAL
        )

    def reserve(prepared: PreparedDelivery, attempt_id: str) -> bool:
        nonlocal intent
        record = read_revision(namespace, prepared.evidence_revision)
        canonical_id = record.get("canonical_id")
        if (
            not isinstance(canonical_id, str)
            or not canonical_id
            or canonical_id != canonical_id.strip()
            or record.get("source_url") != prepared.primary_source
        ):
            return False
        proposed = DeliveryIntent(
            prepared.day, attempt_id, prepared.payload_sha256, canonical_id
        )
        now = clock()
        if (
            begin_delivery_intent(namespace, proposed, now=now)
            is not IntentResult.CREATED
        ):
            return False

        enqueue_archive_event(
            namespace,
            DeliveryAuditEvent(
                proposed.day,
                proposed.attempt_id,
                "claimed",
                now,
                proposed.payload_sha256,
                proposed.canonical_event_id,
            ),
        )
        intent = proposed
        return True

    def archive(outcome: AttemptOutcome) -> bool:
        if intent is None or (
            outcome.day,
            outcome.attempt_id,
            outcome.payload_sha256,
        ) != (intent.day, intent.attempt_id, intent.payload_sha256):
            return False
        # A missing or conflicting fence must never enable claim release,
        # even when this particular invocation can prove it never sent.
        if outcome.status is Outcome.PROVEN_NON_DELIVERY and read_delivery_intent(
            namespace, intent.day
        ) != (intent, None):
            return False
        enqueue_archive_event(
            namespace,
            DeliveryAuditEvent(
                intent.day,
                intent.attempt_id,
                _EVENTS[outcome.status],
                clock(),
                intent.payload_sha256,
                intent.canonical_event_id,
            ),
        )
        # enqueue_archive_event returns None only after an acknowledged CAS
        # or an exact existing record. An exception leaves this unconfirmed.
        return True

    return deliver_prepared(
        namespace,
        trusted_invocation=trusted_invocation,
        verifier_version=verifier_version,
        opens_at=opens_at,
        closes_at=closes_at,
        clock=clock,
        read_history=history,
        transport=transport,
        queue_archive=archive,
        reserve_attempt=reserve,
        authorize=authorize,
    )
