"""Observe current prepared delivery eligibility without transmitting anything."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from src.delivery_preflight import DeliveryRefusal, PreparedDelivery

_CHICAGO = ZoneInfo("America/Chicago")
DELIVERY_SHADOW_NAMESPACE = "digest-shadow-v1"


class PreflightReader(Protocol):
    def __call__(
        self, namespace: str, now: datetime, *, verifier_version: str
    ) -> PreparedDelivery | DeliveryRefusal:
        """Read and verify current prepared state from read-only shadow Redis."""


@dataclass(frozen=True)
class ShadowObservation:
    expected_at: str
    observed_at: str
    status: Literal["eligible", "refused"]
    reason: str | None = None


def observe_shadow_delivery(
    namespace: str,
    expected_at: datetime,
    *,
    verifier_version: str,
    clock: Callable[[], datetime],
    preflight: PreflightReader,
) -> ShadowObservation:
    """Report preflight eligibility at observation time for an expected Chicago slot.

    Compose with preflight_prepared_delivery on a shadow-only read-only runner.
    A delayed observation reports its actual time. It cannot prove what the
    prepared state was at the original slot.
    """
    if namespace != DELIVERY_SHADOW_NAMESPACE and not re.fullmatch(
        r"shadow(?:-[a-z0-9]+)*", namespace
    ):
        raise ValueError("Observation requires a shadow namespace")
    if not verifier_version.strip():
        raise ValueError("A trusted verifier version is required")
    expected = _chicago(expected_at)
    if expected.replace(tzinfo=None) != expected_at.replace(tzinfo=None):
        raise ValueError("Expected time must be a valid Chicago wall time")
    observed = _chicago(clock())
    expected_label, observed_label = expected.isoformat(), observed.isoformat()

    if observed.date() != expected.date():
        return ShadowObservation(expected_label, observed_label, "refused", "wrong_day")
    if observed.astimezone(timezone.utc) < expected.astimezone(timezone.utc):
        return ShadowObservation(
            expected_label, observed_label, "refused", "before_slot"
        )

    try:
        result = preflight(namespace, observed, verifier_version=verifier_version)
    except Exception:
        return ShadowObservation(
            expected_label, observed_label, "refused", "preflight_unavailable"
        )
    if isinstance(result, DeliveryRefusal):
        return ShadowObservation(
            expected_label, observed_label, "refused", result.value
        )
    if not isinstance(result, PreparedDelivery) or result.day != expected.date():
        return ShadowObservation(
            expected_label, observed_label, "refused", "invalid_result"
        )
    return ShadowObservation(expected_label, observed_label, "eligible")


def _chicago(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Observation timestamps must include a timezone")
    return value.astimezone(timezone.utc).astimezone(_CHICAGO)
