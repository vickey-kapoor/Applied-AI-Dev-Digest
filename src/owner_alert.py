"""Send the owner a short plain-text alert in the digest's own Telegram chat.

An alert is not a digest: it never takes, reads or releases the daily delivery
claim, and it carries fixed operational wording rather than a story.

Standard library only, so it still works when installing dependencies failed.
"""

import json
import os
from urllib.request import Request, urlopen

from src.constants import TELEGRAM_API_URL

HEADER = "⚠️ Applied AI Digest alert"
LONGEST_ALERT = 1000


class AlertError(RuntimeError):
    """Telegram did not confirm the alert. Never carries the bot token."""


def send_alert(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    text = text.strip()
    if not token or not chat:
        raise AlertError("Telegram credentials are missing")
    if not text or len(text) > LONGEST_ALERT:
        raise AlertError("An alert needs between 1 and 1000 characters")
    body = {
        "chat_id": chat,
        "text": f"{HEADER}\n\n{text}",
        "disable_web_page_preview": True,
    }
    request = Request(
        TELEGRAM_API_URL.format(token=token),
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=30) as reply:
            accepted = json.loads(reply.read()).get("ok") is True
    except Exception as exc:  # noqa: BLE001
        # The request URL contains the token, so keep only the error's type.
        raise AlertError(f"Telegram request failed: {type(exc).__name__}") from None
    if not accepted:
        raise AlertError("Telegram did not accept the alert")


if __name__ == "__main__":
    send_alert(os.getenv("ALERT_TEXT", ""))
