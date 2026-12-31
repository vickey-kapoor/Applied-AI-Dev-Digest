"""Remember why a stage failed, in words that are safe for a public log.

A note names the error's type, an HTTP status or a brief's word count when there is
one, and the lines of this repository that raised it. It never holds the error's message, because a
message can carry a URL with a token, source text or a model reply.
"""

import sys
import traceback
from pathlib import Path

_SOURCE = Path(__file__).resolve().parent
_FRAMES = 4
_LONGEST = 20
_notes: list[str] = []


def describe(error: BaseException) -> str:
    """Return the type, status and place of an error, and of its direct cause."""
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    frames = [
        f"{Path(frame.filename).stem}.{frame.name}:{frame.lineno}"
        for frame in traceback.extract_tb(error.__traceback__)
        if Path(frame.filename).resolve().is_relative_to(_SOURCE)
    ]
    text = type(error).__name__
    if type(status) is int:
        text += f" {status}"
    words = getattr(error, "words", None)
    if type(words) is int:
        text += f" ({words} words)"
    if frames:
        text += f" at {' > '.join(frames[-_FRAMES:])}"
    if error.__cause__ is not None:
        text += f", caused by {type(error.__cause__).__name__}"
    return text


def note(error: BaseException, about: str = "") -> None:
    """Keep one description for the stage report. `about` must be a public name."""
    text = f"{about}: {describe(error)}" if about else describe(error)
    if text not in _notes and len(_notes) < _LONGEST:
        _notes.append(text)


def drain() -> list[str]:
    """Return every note since the last call and forget them."""
    notes = _notes.copy()
    _notes.clear()
    return notes


def show() -> None:
    """Print every note beside the report, which goes to standard output."""
    for text in drain():
        print(f"Cause: {text}", file=sys.stderr)
