"""Report read-only shadow delivery eligibility for one explicit Chicago slot."""

import argparse
import json
import os
from dataclasses import asdict
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from src.collection_store import _decode_revision, _revision_key
from src.daily_snapshot import _decode_snapshot, _key as snapshot_key
from src.delivery_preflight import DeliveryRefusal, PreparedDelivery, _evaluate
from src.preparation_state import _key as preparation_key, _load
from src.shadow_observation import DELIVERY_SHADOW_NAMESPACE, observe_shadow_delivery

_VERIFIER_VERSION = "shadow-fixture-v1"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _ShadowReader:
    def __init__(self, endpoint: str, token: str):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or not token
        ):
            raise ValueError("Isolated read-only shadow Redis configuration required")
        self._endpoint = endpoint
        self._token = token
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _raw(self, key: str) -> str | None:
        request = Request(
            self._endpoint,
            data=json.dumps(["GET", key]).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with self._opener.open(request, timeout=15) as response:
            reply = json.load(response)
        if (
            not isinstance(reply, dict)
            or "error" in reply
            or "result" not in reply
            or (reply["result"] is not None and not isinstance(reply["result"], str))
        ):
            raise OSError("Invalid shadow Redis read reply")
        return reply["result"]

    def preflight(
        self, namespace: str, now: datetime, *, verifier_version: str
    ) -> PreparedDelivery | DeliveryRefusal:
        if namespace != DELIVERY_SHADOW_NAMESPACE:
            raise ValueError("Invalid shadow delivery namespace")

        def preparation(day: date) -> dict | None:
            raw = self._raw(preparation_key(namespace, day))
            return None if raw is None else _load(raw, day)

        def revision(revision_id: str) -> dict[str, str | bool]:
            return _decode_revision(
                self._raw(_revision_key(namespace, revision_id)), revision_id
            )

        def snapshot(day: date) -> dict | None:
            frozen = _decode_snapshot(self._raw(snapshot_key(namespace, day)), day)
            if frozen is not None:
                for revision_id in frozen["inputs"]["revisions"]:
                    revision(revision_id)
            return frozen

        return _evaluate(
            now.date(),
            verifier_version,
            load_preparation=preparation,
            load_snapshot=snapshot,
            load_revision=revision,
        )


def _clock() -> datetime:
    return datetime.now(timezone.utc)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--expected-at", required=True, help="ISO 8601 Chicago slot with offset"
    )
    args = parser.parse_args()
    if os.environ.get("SHADOW_DELIVERY_OBSERVATION_ENABLED") != "true":
        print(json.dumps({"status": "disabled"}))
        return 0
    try:
        expected = datetime.fromisoformat(args.expected_at)
        reader = _ShadowReader(
            os.environ.get("SHADOW_KV_REST_API_URL", "").strip(),
            os.environ.get("SHADOW_KV_REST_READ_ONLY_TOKEN", "").strip(),
        )
        report = observe_shadow_delivery(
            DELIVERY_SHADOW_NAMESPACE,
            expected,
            verifier_version=_VERIFIER_VERSION,
            clock=_clock,
            preflight=reader.preflight,
        )
    except (ValueError, OSError):
        print(json.dumps({"status": "refused", "reason": "invalid_observation_setup"}))
        return 1
    print(json.dumps(asdict(report), sort_keys=True))
    return 0 if report.status == "eligible" else 1


if __name__ == "__main__":
    raise SystemExit(main())
