"""Send Telegram messages using the Bot API."""

import re
import socket
from collections.abc import Callable
from urllib.parse import urlparse

import requests

from src.constants import TELEGRAM_API_URL, TELEGRAM_MAX_MESSAGE_LENGTH
from src.digest_claim import SendingClaim, validate_attempt
from src.openai_call import unique_fields
from src.logger import get_logger
from src.utils.retry import retry_with_backoff

logger = get_logger(__name__)

MARKDOWN_SPECIAL_CHARS = "\\_*[]()`"


class PreDeliveryError(RuntimeError):
    """Raised ONLY when delivery definitively did not occur before Telegram accepted the request.

    Callers may safely release a durable pre-send claim when this error is raised.
    """


class _SafeConnectRetryError(PreDeliveryError):
    """Internal marker for proven connection-establishment failures safe to retry."""


class AmbiguousDeliveryError(RuntimeError):
    """Raised when the Telegram delivery outcome is ambiguous (read timeout, connection reset,
    5xx gateway error, or malformed response body).

    Callers MUST NOT automatically retry or release durable delivery claims on this error.
    """


def _iter_exception_chain(exc: BaseException):
    """Yield an exception and its nested __cause__/__context__/args exceptions."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        curr = stack.pop()
        if id(curr) in seen:
            continue
        seen.add(id(curr))
        yield curr
        if curr.__cause__ is not None:
            stack.append(curr.__cause__)
        if curr.__context__ is not None:
            stack.append(curr.__context__)
        for arg in getattr(curr, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)


def _is_definitive_connect_establishment_error(exc: BaseException) -> bool:
    """Return True ONLY for proven pre-connect failures (never resets, disconnects, or timeouts)."""

    ambiguous_names = {
        "RemoteDisconnected",
        "ProtocolError",
        "ReadTimeoutError",
        "ChunkedEncodingError",
    }
    definitive_names = {
        "NewConnectionError",
        "NameResolutionError",
        "ConnectTimeoutError",
    }

    found_definitive = isinstance(exc, requests.ConnectTimeout)
    for node in _iter_exception_chain(exc):
        node_name = type(node).__name__
        if isinstance(node, (ConnectionResetError, BrokenPipeError, requests.ReadTimeout)) or node_name in ambiguous_names:
            return False
        if isinstance(node, (ConnectionRefusedError, socket.gaierror)) or node_name in definitive_names:
            found_definitive = True

    return found_definitive


def _validate_url(url: str) -> str:
    """
    Validate and sanitize URL.

    Returns empty string if URL is invalid or potentially malicious.
    """
    if not url or not isinstance(url, str):
        return ""

    url = url.strip()

    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return ""
        if not parsed.netloc:
            return ""
    except Exception:
        return ""

    suspicious_patterns = [
        r'javascript:',
        r'data:',
        r'vbscript:',
        r'<script',
        r'onclick',
        r'onerror',
    ]
    for pattern in suspicious_patterns:
        if re.search(pattern, url, re.IGNORECASE):
            return ""

    return url


def _truncate(text: str, max_len: int) -> str:
    """Truncate text to max length, adding ellipsis if needed."""
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rsplit(" ", 1)[0] + "..."


def _truncate_message(message: str) -> str:
    """Truncate message to Telegram's maximum message length."""
    if len(message) <= TELEGRAM_MAX_MESSAGE_LENGTH:
        return message
    return message[: TELEGRAM_MAX_MESSAGE_LENGTH - 3].rsplit("\n", 1)[0] + "..."


def _escape_markdown(text: str) -> str:
    """Escape Telegram Markdown special characters in user-controlled text."""
    if not text:
        return ""

    escaped = text
    for char in MARKDOWN_SPECIAL_CHARS:
        escaped = escaped.replace(char, f"\\{char}")
    return escaped


# Topic id -> Telegram hashtag, mirroring topic_config.DEFAULT_TOPICS.
TOPIC_LABELS = {
    "model_releases": "#ModelRelease",
    "product_api": "#ProductAPI",
    "lab_research": "#LabResearch",
    "agents_tooling": "#Agents",
    "benchmarks": "#Benchmarks",
    "safety_system_cards": "#SafetySystemCards",
    "open_weights": "#OpenWeights",
    "infrastructure": "#Infrastructure",
    "multimodal": "#Multimodal",
    # The two retired topics keep their tags: a digest sent before the
    # 28-Oct-2026 audit can still be re-rendered from history, and a stored
    # topic_id should not come back as a blank hashtag.
    "enterprise_deployment": "#Enterprise",
    "policy_regulation": "#Policy",
}

# Fallback tag when an item carries no topic_id.
TYPE_TAGS = {
    "announcement": "#Announcement",
    "release": "#Release",
    "discussion": "#Discussion",
    "paper": "#Paper",
}

# release_type -> badge shown next to the source.
RELEASE_TYPE_BADGES = {
    "model": "🧠 model",
    "product": "📦 product",
    "api": "🔌 API",
    "research": "📄 research",
    "open-weights": "🔓 open weights",
    "open weights": "🔓 open weights",
    "infrastructure": "⚙️ infrastructure",
    "safety": "🛡 safety",
    "policy": "⚖️ policy",
}

# Structured brief sections rendered into the message, in order.
MESSAGE_SECTIONS = (
    ("what_shipped", "What shipped"),
    ("capabilities", "Capabilities"),
    ("availability", "Availability"),
    ("why_it_matters", "Why it matters"),
    ("caveats", "Caveats"),
)


HEADLINE_LIMIT = 0


def _format_headlines(items: list[dict] | None) -> list[str]:
    """Disabled: daily Telegram delivery is strictly limited to one topic with no extra headlines."""
    return []


def format_digest_message(item: dict, also: list[dict] | None = None) -> str:
    """
    Format the daily digest: strictly a single approved topic with zero extra headlines.

    Args:
        item: The top pick, with title, source, url and the structured brief
        also: Ignored (retained only for call-site signature compatibility)

    Returns:
        Formatted message string with Markdown
    """
    if also:
        logger.debug("Ignoring %d secondary headline(s); single-topic Telegram policy active", len(also))
    if not item:
        return "*AI Dev Digest*\n\nNo updates found today."

    title = _escape_markdown(item.get("title", "Untitled"))
    source = _escape_markdown(item.get("source", "Unknown"))
    url = _validate_url(item.get("url", ""))

    # Build topic tag from topic_id (preferred) or item type fallback
    topic_id = item.get("topic_id", "")
    tag = TOPIC_LABELS.get(topic_id) or TYPE_TAGS.get(item.get("type", ""), "#Update")

    # Release-type badge
    release_type = item.get("release_type", "").lower().strip()
    badge = RELEASE_TYPE_BADGES.get(release_type)
    badge_str = f" · {badge}" if badge else ""

    # Structured brief fields
    sections = [
        (label, _escape_markdown(item.get(key, "")))
        for key, label in MESSAGE_SECTIONS
    ]

    # Fall back to flat summary if the structured brief is missing
    if not any(text for _, text in sections):
        summary = _escape_markdown(item.get("summary", ""))
        return f"""{tag} · {source}{badge_str}

*{title}*

{summary}

{url}"""

    lines = [f"{tag} · {source}{badge_str}", "", f"*{title}*"]

    for label, text in sections:
        if text:
            lines += ["", f"*{label}*", text]

    if url:
        lines += ["", url]

    return "\n".join(lines)


def format_quiet_day_message(reason: str) -> str:
    """Format an internal abstention note (not sent to Telegram under silent-quiet-day policy)."""
    return f"*AI Dev Digest*\n\nNo digest today — {_escape_markdown(reason)}."


@retry_with_backoff(exceptions=(_SafeConnectRetryError,))
def _post_telegram_once(
    url: str,
    payload: dict,
    claim: SendingClaim,
    *,
    before_attempt: Callable[[], None] | None = None,
) -> dict:
    """POST to Telegram Bot API, retrying ONLY proven pre-connect failures."""
    validate_attempt(claim, payload["text"])
    if before_attempt is not None:
        before_attempt()
    try:
        resp = requests.post(url, json=payload, allow_redirects=False, timeout=(10, 30))
    except requests.ReadTimeout as exc:
        raise AmbiguousDeliveryError(
            f"Telegram read timeout after request may have been accepted: {type(exc).__name__}"
        ) from exc
    except requests.ConnectionError as exc:
        if _is_definitive_connect_establishment_error(exc):
            raise _SafeConnectRetryError(
                f"Telegram pre-connect failure (safe to retry): {type(exc).__name__}"
            ) from exc
        raise AmbiguousDeliveryError(
            f"Telegram connection error with ambiguous delivery outcome: {type(exc).__name__}"
        ) from exc
    except requests.RequestException as exc:
        if _is_definitive_connect_establishment_error(exc):
            raise _SafeConnectRetryError(
                f"Telegram pre-connect failure (safe to retry): {type(exc).__name__}"
            ) from exc
        raise AmbiguousDeliveryError(
            f"Telegram transport error with ambiguous delivery outcome: {type(exc).__name__}"
        ) from exc

    status_code = resp.status_code
    if type(status_code) is not int or not (200 <= status_code < 300 or 400 <= status_code < 500):
        raise AmbiguousDeliveryError("Unexpected Telegram HTTP status")
    # Parse even a 4xx response. A conflicting success receipt must retain the lock.
    try:
        result = resp.json(object_pairs_hook=unique_fields)
    except Exception as exc:
        raise AmbiguousDeliveryError(
            f"Telegram returned malformed JSON response; delivery outcome ambiguous: {type(exc).__name__}"
        ) from exc

    if not isinstance(result, dict):
        raise AmbiguousDeliveryError(
            f"Telegram returned non-object JSON payload ({type(result).__name__}); delivery outcome ambiguous"
        )

    if "ok" not in result or not isinstance(result["ok"], bool):
        raise AmbiguousDeliveryError(
            f"Telegram returned missing or non-boolean 'ok' field ({type(result.get('ok')).__name__}); delivery outcome ambiguous"
        )

    if result["ok"] is True:
        receipt = result.get("result")
        if (status_code >= 400 or "error_code" in result or "description" in result
                or not isinstance(receipt, dict) or type(receipt.get("message_id")) is not int):
            raise AmbiguousDeliveryError("Conflicting or incomplete Telegram receipt")
        return result

    error_code = result.get("error_code")
    if (type(error_code) is not int or not 400 <= error_code < 500
            or (status_code >= 400 and error_code != status_code)
            or set(result) - {"ok", "error_code", "description", "parameters"}):
        raise AmbiguousDeliveryError("Missing or contradictory Telegram rejection")
    raise PreDeliveryError(f"Telegram API rejected request ({error_code})")


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    message: str,
    *,
    claim: SendingClaim,
    before_attempt: Callable[[], None] | None = None,
) -> bool:
    """
    Send a single-topic message via Telegram Bot API.

    The optional gate may refuse a request by raising before any I/O. It runs
    after claim validation and immediately before each POST, including retries.

    Delivery safety guarantees:
    - Retries automatically ONLY on proven connection-establishment failures
      (ConnectTimeout, ConnectionRefusedError, DNS resolution failure).
    - Only a consistent Telegram rejection with a 4xx code raises ``PreDeliveryError``
      (safe to release a durable pre-send claim).
    - Read timeouts, connection resets/disconnects, HTTP 5xx, and malformed JSON
      responses raise ``AmbiguousDeliveryError`` WITHOUT automatic retry so
      callers keep the durable delivery claim locked.
    """
    if not message.strip() or len(message) > TELEGRAM_MAX_MESSAGE_LENGTH:
        raise PreDeliveryError("Invalid message length. Refusing to alter verified payload")
    url = TELEGRAM_API_URL.format(token=bot_token)
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False,
    }

    _post_telegram_once(url, payload, claim, before_attempt=before_attempt)
    logger.info("Telegram accepted message")
    return True
