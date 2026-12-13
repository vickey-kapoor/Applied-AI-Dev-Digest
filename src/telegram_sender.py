"""Send Telegram messages using the Bot API."""

import re
import socket
from urllib.parse import urlparse

import requests

from src.constants import TELEGRAM_API_URL, TELEGRAM_MAX_MESSAGE_LENGTH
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
    if isinstance(exc, requests.ConnectTimeout):
        return True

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

    found_definitive = False
    for node in _iter_exception_chain(exc):
        node_name = type(node).__name__
        if isinstance(node, (ConnectionResetError, BrokenPipeError)) or node_name in ambiguous_names:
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


def format_research_message(research: dict) -> str:
    """
    Format item into a Telegram message using the structured dev digest format.

    Args:
        research: Item dictionary with title, source, url, and structured summary fields

    Returns:
        Formatted message string with Markdown
    """
    if not research:
        return "*Applied AI Dev Digest*\n\nNo updates found today."

    title = _escape_markdown(research.get("title", "Untitled"))
    source = _escape_markdown(research.get("source", "Unknown"))
    url = _validate_url(research.get("url", ""))

    # Build topic tag from topic_id (preferred) or item type fallback
    topic_id = research.get("topic_id", "")
    topic_labels = {
        "computer_use": "#ComputerUse",
        "models": "#Models",
        "apis": "#APIs",
        "frameworks": "#Frameworks",
        "inference": "#Inference",
        "finetuning": "#FineTuning",
        "rag": "#RAG",
        "agents": "#Agents",
        "opensource": "#OpenSource",
        "safety": "#Safety",
        "hardware": "#Hardware",
    }
    type_tags = {"announcement": "#Announcement", "release": "#Release", "discussion": "#Discussion"}
    tag = topic_labels.get(topic_id) or type_tags.get(research.get("type", ""), "#Update")

    # Effort indicator
    effort_map = {"low": "🟢", "medium": "🟡", "high": "🔴"}
    effort_label = {"low": "quick win", "medium": "afternoon project", "high": "deep dive"}
    effort = research.get("effort", "").lower().strip()
    effort_str = f" · {effort_map[effort]} {effort_label[effort]}" if effort in effort_map else ""

    # Structured summary fields
    why = _escape_markdown(research.get("why_it_matters", ""))
    what = _escape_markdown(research.get("what_it_is", ""))
    how = _escape_markdown(research.get("how_to_use_it", ""))
    take = _escape_markdown(research.get("dev_take", ""))

    # Fall back to flat summary if structured fields are missing
    if not why and not what:
        summary = _escape_markdown(research.get("summary", ""))
        message = f"""{tag} · {source}{effort_str}

*{title}*

{summary}

{url}"""
        return message

    lines = [f"{tag} · {source}{effort_str}", "", f"*{title}*"]

    if why:
        lines += ["", "*Why it matters*", why]
    if what:
        lines += ["", "*What it is*", what]
    if how:
        lines += ["", "*How to use it*", how]
    if take:
        lines += ["", "*Dev take*", take]

    if url:
        lines += ["", url]

    return "\n".join(lines)


@retry_with_backoff(max_retries=2, base_delay=1.0, exceptions=(_SafeConnectRetryError,))
def _post_telegram_request(url: str, payload: dict) -> requests.Response:
    """POST to Telegram Bot API, retrying ONLY proven connection-establishment failures.

    Read timeouts, connection resets, remote disconnects, and 5xx gateway errors raise
    AmbiguousDeliveryError WITHOUT automatic retry.
    """
    try:
        resp = requests.post(url, json=payload, timeout=30)
    except requests.ConnectTimeout as exc:
        raise _SafeConnectRetryError(f"Telegram connection establishment timed out: {exc}") from exc
    except requests.Timeout as exc:
        raise AmbiguousDeliveryError(
            f"Telegram request timed out (delivery state ambiguous — do not blindly resend): {exc}"
        ) from exc
    except requests.ConnectionError as exc:
        if _is_definitive_connect_establishment_error(exc):
            raise _SafeConnectRetryError(f"Telegram connection refused/unresolved: {exc}") from exc
        raise AmbiguousDeliveryError(
            f"Telegram connection reset or interrupted after connect (delivery state ambiguous): {exc}"
        ) from exc
    except requests.RequestException as exc:
        raise AmbiguousDeliveryError(f"Ambiguous Telegram transport error: {exc}") from exc

    status_code = getattr(resp, "status_code", None)
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        if isinstance(status_code, int) and 400 <= status_code < 500:
            raise PreDeliveryError(f"Telegram rejected request with HTTP {status_code}: {exc}") from exc
        raise AmbiguousDeliveryError(
            f"Telegram returned ambiguous HTTP status {status_code}: {exc}"
        ) from exc
    return resp


def send_telegram_message(bot_token: str, chat_id: str, message: str) -> bool:
    """
    Send a message via Telegram Bot API.

    Delivery guarantee:
      - Retries ONLY proven connection-establishment failures (_SafeConnectRetryError).
      - Raises PreDeliveryError on explicit 4xx or Telegram {"ok": false} rejections.
      - Raises AmbiguousDeliveryError (NO retry) on read timeouts, connection resets,
        5xx responses, or malformed JSON bodies so callers keep durable claims locked.
    """
    message = _truncate_message(message)
    url = TELEGRAM_API_URL.format(token=bot_token)
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False,
    }

    resp = _post_telegram_request(url, payload)

    try:
        result = resp.json()
    except Exception as exc:
        raise AmbiguousDeliveryError(
            f"Malformed Telegram response body after HTTP 200 (delivery state ambiguous): {exc}"
        ) from exc

    if not isinstance(result, dict) or "ok" not in result:
        raise AmbiguousDeliveryError(
            f"Unexpected Telegram response schema (delivery state ambiguous): {result!r}"
        )

    if result.get("ok") is not True:
        raise PreDeliveryError(f"Telegram API rejected message: {result}")

    logger.info("Telegram message sent to chat %s", chat_id)
    return True
