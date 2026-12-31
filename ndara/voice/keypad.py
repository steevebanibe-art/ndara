"""Keys pressed by the caller (design, section 14).

The keypad always works, at any moment of the call. This module only reads the keys; what they
mean for the interview is decided by the session and the desk.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .types import OpenQuestion, Phase


@dataclass(frozen=True)
class KeyAction:
    kind: Literal["wait", "submit", "repeat", "skip", "yes", "no", "language", "invalid"]
    digits: str = ""


def _longest(question: OpenQuestion) -> int:
    """The most digits an answer can have: one when the maximum is 7."""
    return len(str(int(question.maximum))) if question.maximum is not None else 6


class KeypadBuffer:
    """Collects the digits of a number. For everything else, one key is enough."""

    def __init__(self) -> None:
        self._digits = ""

    def press(self, digit: str, *, phase: Phase, question: OpenQuestion | None) -> KeyAction:
        if digit == "*":
            typed, self._digits = self._digits, ""
            return KeyAction("wait") if typed else KeyAction("repeat")
        if phase in ("opening", "consent"):
            return KeyAction({"1": "yes", "2": "no", "9": "language"}.get(digit, "invalid"), digit)
        if question is None:                           # wrap-up
            return KeyAction({"1": "yes", "2": "no"}.get(digit, "invalid"), digit)
        if question.type == "numeric":
            return self._number(digit, question)
        if digit == "#":
            return KeyAction("skip")
        if any(option.get("dtmf") == digit for option in question.options):
            return KeyAction("submit", digit)
        return KeyAction("invalid", digit)

    def _number(self, digit: str, question: OpenQuestion) -> KeyAction:
        if digit == "#":
            return self._take() if self._digits else KeyAction("skip")
        if not digit.isdigit():
            return KeyAction("invalid", digit)
        self._digits += digit
        if len(self._digits) >= _longest(question):
            return self._take()
        return KeyAction("wait", self._digits)

    def _take(self) -> KeyAction:
        digits, self._digits = self._digits, ""
        return KeyAction("submit", digits)

    def pause(self) -> KeyAction:
        """The caller stopped typing."""
        return self._take() if self._digits else KeyAction("wait")

    def clear(self) -> None:
        self._digits = ""
