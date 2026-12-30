"""Send the prepared brief at most once and archive the outcome."""

from collections.abc import Callable
from datetime import date
from functools import partial

from src.collection_store import read_revision
from src.delivery_intent import DeliveryIntent, read_delivery_intent
from src.delivery_preflight import DeliveryRefusal
from src.digest_claim import SendingClaim
from src.editorial_scope import VERIFIER_VERSION
from src.failure_notes import note
from src.fenced_delivery import deliver_with_intent
from src.missed_day import read_missed
from src.morning_archive import (
    day_is_closed,
    keep_day_evidence,
    read_selection_history,
)
from src.morning_runtime import (
    DELIVER_AT,
    DELIVERY_CLOSES,
    NAMESPACE,
    Runtime,
    close_missed,
    missed_report,
    settle_previous,
    settle_today,
    today,
)
from src.preparation_state import read_preparation
from src.prepared_delivery import (
    DeliveryHistory,
    DeliveryResult,
    DeliveryStop,
    Outcome,
    Transport,
)
from src.ready_record import is_complete
from src.telegram_sender import PreDeliveryError


def _history(
    runtime: Runtime, day: date, own: DeliveryIntent | None
) -> DeliveryHistory:
    if read_missed(NAMESPACE, day) is not None:
        return DeliveryHistory.TERMINAL
    if own is not None:
        # Both ledgers were read before the claim. The fence reader has just
        # confirmed that this attempt still owns the day.
        return DeliveryHistory.CLEAR
    if day_is_closed(
        day, runtime.archive, runtime.legacy_ledger
    ) or _repeats_a_delivery(runtime, day):
        return DeliveryHistory.TERMINAL
    # Nothing may be sent that a later run could not archive. A failure here
    # stops the attempt before the claim.
    keep_day_evidence(NAMESPACE, day)
    return DeliveryHistory.CLEAR


def _closed_status(day: date) -> str:
    fence = read_delivery_intent(NAMESPACE, day)
    if fence is None or fence[1] is None:
        return "held"
    return (
        "already_delivered"
        if fence[1].outcome.value == Outcome.DELIVERED.value
        else fence[1].outcome.value
    )


def _describe(
    day: date,
    result: DeliveryResult | DeliveryStop | DeliveryRefusal,
) -> str:
    if isinstance(result, DeliveryResult):
        return result.outcome.status.value
    prepared = read_preparation(NAMESPACE, day)
    if prepared is not None and prepared["status"] == "skipped":
        return "skipped"
    if result in {DeliveryStop.HISTORY_BLOCKED, DeliveryStop.CLAIM_HELD} or (
        result is DeliveryStop.OUTSIDE_WINDOW
        and read_delivery_intent(NAMESPACE, day) is not None
    ):
        return _closed_status(day)
    return result.value


def _proving(send: Transport) -> Transport:
    """Report non-delivery when the transport stopped before any request.

    The transport runs the guard immediately before each request. If the guard
    never passed, for example because Redis did not answer, nothing was sent.
    """

    def transport(
        payload: str, *, claim: SendingClaim, before_attempt: Callable[[], None]
    ) -> bool:
        passed = False

        def guard() -> None:
            nonlocal passed
            before_attempt()
            passed = True

        try:
            return send(payload, claim=claim, before_attempt=guard)
        except PreDeliveryError:
            raise
        except Exception as error:
            note(error)
            if passed:
                raise
            raise PreDeliveryError("No request was started") from error

    return transport


def _repeats_a_delivery(runtime: Runtime, day: date) -> bool:
    """Check the prepared story again. The archive may have changed since 05:00."""
    prepared = read_preparation(NAMESPACE, day)
    if prepared is None or prepared["status"] != "ready":
        return False
    source = read_revision(NAMESPACE, prepared["evidence_revision"])
    return source["canonical_id"] in read_selection_history(
        NAMESPACE, day, runtime.archive, runtime.legacy_ledger
    )


def deliver(runtime: Runtime) -> dict:
    """Send today's exact prepared payload at most once, then archive the outcome."""
    day = today(runtime.now())
    if not settle_previous(runtime):
        return {"status": "archive_unsettled"}
    try:
        # Before the claim: a sender without credentials must not hold the day.
        send = _proving(runtime.transport())
    except Exception as error:
        note(error)
        if close_missed(runtime, day) is not None:
            return missed_report(runtime, day)
        return {
            "status": "credentials_unavailable",
            "archive_settled": settle_today(runtime, day),
        }
    result = deliver_with_intent(
        NAMESPACE,
        trusted_invocation=runtime.trusted,
        verifier_version=VERIFIER_VERSION,
        opens_at=DELIVER_AT,
        closes_at=DELIVERY_CLOSES,
        clock=runtime.now,
        read_history=partial(_history, runtime),
        transport=send,
        authorize=runtime.active,
        verify_record=is_complete,
    )
    if (
        not isinstance(result, DeliveryResult)
        and result is not DeliveryStop.SENDER_INACTIVE
        and close_missed(runtime, day) is not None
    ):
        return missed_report(runtime, day)
    settled = settle_today(runtime, day)
    report = {"status": _describe(day, result), "archive_settled": settled}
    if isinstance(result, DeliveryResult):
        report["claim_update_confirmed"] = result.claim_update_confirmed
    return report


def archive(runtime: Runtime) -> dict:
    """Repair unfinished archive writes. This stage has no way to send."""
    settled = settle_previous(runtime)
    settled = settle_today(runtime, today(runtime.now())) and settled
    return {"status": "archived" if settled else "archive_unsettled"}
