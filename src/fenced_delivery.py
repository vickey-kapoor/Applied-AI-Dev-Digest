"""Wire prepared delivery to a durable pre-request intent and archive queue."""

from collections.abc import Callable
from datetime import date, datetime, time

from src.collection_store import read_revision
from src.delivery_audit import DeliveryAuditEvent, EventType
from src.delivery_intent import (
    ArchivedIntent,
    DeliveryIntent,
    IntentResult,
    TerminalOutcome,
    begin_delivery_intent,
    read_delivery_intent,
    replace_unsent_intent,
)
from src.delivery_preflight import DeliveryRefusal, PreparedDelivery
from src.pending_archive import enqueue_archive_event, recorded_archive_events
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

# The primary run and one backup. A provider that rejects both is not retried.
MAX_ATTEMPTS = 2


def _provably_unsent(
    namespace: str, intent: DeliveryIntent, proof: ArchivedIntent | None
) -> bool:
    """Require recorded non-delivery for every attempt made on this day.

    Nothing is inferred. An attempt without an outcome, with another outcome,
    or with evidence for a different payload keeps the day closed.
    """
    if proof is not None and proof.outcome is not TerminalOutcome.PROVEN_NON_DELIVERY:
        return False
    outcomes: dict[str, list[DeliveryAuditEvent]] = {}
    for event in recorded_archive_events(namespace, intent.day):
        attempt = outcomes.setdefault(event.attempt_id, [])
        if event.event_type != "claimed":
            attempt.append(event)
    return (
        len(outcomes) < MAX_ATTEMPTS
        and all(
            [event.event_type for event in attempt] == ["proven_non_delivery"]
            for attempt in outcomes.values()
        )
        and any(
            (event.payload_sha256, event.canonical_event_id)
            == (intent.payload_sha256, intent.canonical_event_id)
            for event in outcomes.get(intent.attempt_id, [])
        )
    )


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
    verify_record: Callable[[dict, dict], bool] | None = None,
) -> DeliveryResult | DeliveryStop | DeliveryRefusal:
    """Run a prepared delivery with a durable intent and a guarded transport.

    The history reader checks terminal events and unresolved attempts. It may
    disregard only the exact pending intent supplied by this invocation. The
    transport must use the supplied guard before each request. Archive writes
    here queue metadata only. Git reconciliation runs separately.
    """
    intent = None
    reserved_day: date | None = None

    def history(day: date) -> DeliveryHistory:
        existing = read_delivery_intent(namespace, day)
        if existing is None:
            if intent is not None:
                # The currently owned fence has disappeared.
                return DeliveryHistory.UNRESOLVED
            return read_history(day, None)
        if existing == (intent, None):
            return read_history(day, intent)
        if intent is None and _provably_unsent(namespace, *existing):
            return read_history(day, None)
        return (
            DeliveryHistory.UNRESOLVED
            if existing[1] is None
            else DeliveryHistory.TERMINAL
        )

    def reserve(prepared: PreparedDelivery, attempt_id: str) -> bool:
        nonlocal intent, reserved_day
        reserved_day = prepared.day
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
        # The claim is held now, so no other attempt can change this evidence.
        previous = read_delivery_intent(namespace, prepared.day)
        if previous is None:
            # Queued events without a fence mean the fence itself was lost.
            created = (
                not recorded_archive_events(namespace, prepared.day)
                and begin_delivery_intent(namespace, proposed, now=now)
                is IntentResult.CREATED
            )
        else:
            created = _provably_unsent(namespace, *previous) and replace_unsent_intent(
                namespace, previous[0], proposed, now=now
            )
        if not created:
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

    def no_other_attempt(attempt_id: str) -> bool:
        """Tell a failed reservation of our own from another attempt's fence."""
        if reserved_day is None:
            return False
        existing = read_delivery_intent(namespace, reserved_day)
        if existing is None:
            return all(
                event.attempt_id == attempt_id
                for event in recorded_archive_events(namespace, reserved_day)
            )
        return existing[0].attempt_id == attempt_id or _provably_unsent(
            namespace, *existing
        )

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
        verify_record=verify_record,
        no_other_attempt=no_other_attempt,
    )
