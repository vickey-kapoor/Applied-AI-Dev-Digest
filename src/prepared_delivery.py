"""Orchestrate one prepared delivery with explicit policy and transport."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import Enum
from typing import Any, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.delivery_preflight import (
    DeliveryRefusal,
    PreparedDelivery,
    preflight_prepared_delivery,
)
from src.digest_claim import (
    PREPARED_OWNER,
    SendingClaim,
    acquire_sending_claim,
    mark_ambiguous_today,
    mark_delivered_today,
    mark_pre_delivery_failed,
    release_pre_delivery_claim,
    validate_attempt,
)
from src.failure_notes import note
from src.telegram_sender import PreDeliveryError

_CHICAGO = ZoneInfo("America/Chicago")


class DeliveryHistory(str, Enum):
    CLEAR = "clear"
    TERMINAL = "terminal"
    UNRESOLVED = "unresolved"


class DeliveryStop(str, Enum):
    UNTRUSTED = "untrusted"
    INVALID_CLOCK = "invalid_clock"
    OUTSIDE_WINDOW = "outside_window"
    HISTORY_BLOCKED = "history_blocked"
    HISTORY_UNAVAILABLE = "history_unavailable"
    CLAIM_HELD = "claim_held"
    SENDER_INACTIVE = "sender_inactive"
    CLAIM_UNAVAILABLE = "claim_unavailable"
    INTENT_UNCONFIRMED = "intent_unconfirmed"


class Outcome(str, Enum):
    DELIVERED = "delivered"
    AMBIGUOUS = "ambiguous_delivery"
    PROVEN_NON_DELIVERY = "proven_non_delivery"


@dataclass(frozen=True)
class AttemptOutcome:
    day: date
    attempt_id: str
    status: Outcome
    payload_sha256: str


@dataclass(frozen=True)
class DeliveryResult:
    outcome: AttemptOutcome
    claim_update_confirmed: bool
    archive_queued: bool


class Transport(Protocol):
    def __call__(
        self, payload: str, *, claim: SendingClaim, before_attempt: Callable[[], None]
    ) -> bool:
        """Call the guard immediately before every attempt, including safe retries."""


def deliver_prepared(
    namespace: str,
    *,
    trusted_invocation: bool,
    verifier_version: str,
    opens_at: time,
    closes_at: time,
    clock: Callable[[], datetime],
    read_history: Callable[[date], DeliveryHistory],
    transport: Transport,
    queue_archive: Callable[[AttemptOutcome], bool],
    reserve_attempt: Callable[[PreparedDelivery, str], bool] | None = None,
    no_other_attempt: Callable[[str], bool] | None = None,
    authorize: Callable[[], bool] | None = None,
    verify_record: Callable[[dict, dict], bool] | None = None,
) -> DeliveryResult | DeliveryStop | DeliveryRefusal:
    """Run one attempt without formatting, fetching, or choosing another brief.

    The caller authenticates the invocation, supplies the approved window and
    provides a history check covering today and unresolved older attempts. The transport may retry only
    proven pre-connect failures and must run the supplied guard each time.
    An optional check decides, after a failed reservation, whether a different
    attempt may already have sent today. Without it the claim stays locked.
    An optional authorization must return True immediately before the claim and
    again before each request. Another may prove the stored record again.
    """
    if trusted_invocation is not True:
        return DeliveryStop.UNTRUSTED
    if (
        opens_at.tzinfo is not None
        or closes_at.tzinfo is not None
        or opens_at >= closes_at
    ):
        raise ValueError("Delivery requires a nonempty Chicago wall-clock window")
    now = _local_time(clock())
    if now is None:
        return DeliveryStop.INVALID_CLOCK
    if not opens_at <= now.time() < closes_at:
        return DeliveryStop.OUTSIDE_WINDOW

    try:
        history = read_history(now.date())
    except Exception as error:
        note(error)
        return DeliveryStop.HISTORY_UNAVAILABLE
    if history is not DeliveryHistory.CLEAR:
        return DeliveryStop.HISTORY_BLOCKED

    proof: dict[str, Any] = (
        {} if verify_record is None else {"verify_record": verify_record}
    )
    prepared = preflight_prepared_delivery(
        namespace, now, verifier_version=verifier_version, **proof
    )
    if isinstance(prepared, DeliveryRefusal):
        return prepared
    # The last check before the claim, so an inactive sender never takes it.
    if authorize is not None and not _confirmed(authorize):
        return DeliveryStop.SENDER_INACTIVE
    attempt_id = uuid4().hex
    options: dict[str, Any] = {}
    if reserve_attempt is not None:
        # The claim names its attempt. All attempts of a day share one payload.
        options["owner"] = PREPARED_OWNER + attempt_id
    if no_other_attempt is not None:
        options["retry_unsent"] = True
    try:
        acquired, claim = acquire_sending_claim(
            message=prepared.payload,
            expected_day=prepared.day.isoformat(),
            **options,
        )
    except Exception as error:
        note(error)
        return DeliveryStop.CLAIM_UNAVAILABLE
    if acquired is not True:
        return DeliveryStop.CLAIM_HELD

    def before_attempt() -> None:
        try:
            current_history = read_history(prepared.day)
        except Exception as exc:
            raise PreDeliveryError(
                "Delivery history unavailable before transmission"
            ) from exc
        if current_history is not DeliveryHistory.CLEAR:
            raise PreDeliveryError("Delivery history closed before transmission")
        if authorize is not None and not _confirmed(authorize):
            raise PreDeliveryError("Sender is no longer active")
        validate_attempt(claim, prepared.payload)
        local = _local_time(clock())
        if (
            local is None
            or local.date() != prepared.day
            or not opens_at <= local.time() < closes_at
        ):
            raise PreDeliveryError(
                "Prepared delivery window closed before transmission"
            )

    if reserve_attempt is not None and not _confirmed(
        lambda: reserve_attempt(prepared, attempt_id)
    ):
        # This attempt never called the transport. An earlier one may have, if its
        # claim was lost, and then the day must stay closed.
        if no_other_attempt is None:
            return DeliveryStop.INTENT_UNCONFIRMED
        if _confirmed(lambda: no_other_attempt(attempt_id)):
            _confirmed(lambda: mark_pre_delivery_failed("intent_unconfirmed", claim))
        else:
            _confirmed(lambda: mark_ambiguous_today("competing_attempt", claim))
        return DeliveryStop.INTENT_UNCONFIRMED
    try:
        try:
            before_attempt()
        except Exception as exc:
            raise PreDeliveryError("The transport was never called") from exc
        accepted = transport(
            prepared.payload, claim=claim, before_attempt=before_attempt
        )
    except PreDeliveryError as error:
        note(error)
        status = Outcome.PROVEN_NON_DELIVERY
    except Exception as error:
        note(error)
        status = Outcome.AMBIGUOUS
    else:
        status = Outcome.DELIVERED if accepted is True else Outcome.AMBIGUOUS

    outcome = AttemptOutcome(prepared.day, attempt_id, status, prepared.payload_sha256)
    if status is Outcome.PROVEN_NON_DELIVERY:
        archived = _confirmed(lambda: queue_archive(outcome))
        # Keep the exact claim locked until non-delivery evidence is queued.
        updated = archived and _confirmed(
            lambda: release_pre_delivery_claim("proven_non_delivery", owner=claim)
        )
    else:
        if status is Outcome.DELIVERED:
            updated = _confirmed(lambda: mark_delivered_today(owner=claim))
        else:
            updated = _confirmed(
                lambda: mark_ambiguous_today("transport_unconfirmed", owner=claim)
            )
        archived = _confirmed(lambda: queue_archive(outcome))
    return DeliveryResult(outcome, updated, archived)


def _local_time(value: datetime) -> datetime | None:
    return None if value.utcoffset() is None else value.astimezone(_CHICAGO)


def _confirmed(write: Callable[[], bool]) -> bool:
    try:
        return write() is True
    except Exception as error:
        note(error)
        return False
