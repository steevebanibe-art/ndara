"""ConversationRelay messages: read what Twilio sends, build what we send.

Field names come from the official message reference (design, section 24). Outgoing messages
hold only documented fields, and empty ones are left out: Twilio rejects anything else with
error 64107 and closes the connection after ten bad messages in a row.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Union

KEYS = "0123456789*#ABCD"

_ERROR_CODE = re.compile(r"\b(\d{5})\b")


@dataclass(frozen=True)
class Setup:
    session_id: str
    call_sid: str
    account_sid: str
    from_number: str
    to_number: str
    direction: str
    parameters: Mapping[str, str] = field(default_factory=dict)
    reconnect: bool = False
    attempt: int = 0

    def __repr__(self) -> str:
        """Without the numbers, the ids and the token: this object must be safe to log."""
        return (f"Setup(direction={self.direction!r}, reconnect={self.reconnect}, "
                f"attempt={self.attempt})")


@dataclass(frozen=True)
class CallerWords:
    text: str
    lang: str
    final: bool
    turn_state: str | None = None


@dataclass(frozen=True)
class KeyPress:
    digit: str


@dataclass(frozen=True)
class Interrupted:
    played: str | None                   # utteranceUntilInterrupt
    after_ms: int | None


@dataclass(frozen=True)
class RelayInfo:
    name: str
    value: Any


@dataclass(frozen=True)
class RelayError:
    description: str
    code: int | None                     # found in the description when present


@dataclass(frozen=True)
class UnknownMessage:
    type: str


Inbound = Union[Setup, CallerWords, KeyPress, Interrupted, RelayInfo, RelayError, UnknownMessage]


class ProtocolError(ValueError):
    """Not JSON, or a required field is missing. The message never holds the content."""


# --------------------------------------------------------------------------
# From Twilio
# --------------------------------------------------------------------------

def _text(data: Mapping[str, Any], key: str, *, required: bool = False) -> str:
    value = data.get(key)
    if isinstance(value, str):
        return value
    if required:
        raise ProtocolError(f"missing field: {key}")
    return ""


def _integer(value: Any) -> int | None:
    """Python also reads Infinity and NaN in JSON: they are no integers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if isinstance(value, int) or math.isfinite(value) else None


def parse_inbound(raw: str) -> Inbound:
    """One frame, as a typed message. ProtocolError when it cannot be read."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        raise ProtocolError("not JSON") from None
    if not isinstance(data, dict):
        raise ProtocolError("not a JSON object")
    kind = data.get("type")
    if not isinstance(kind, str) or not kind:
        raise ProtocolError("missing field: type")

    if kind == "setup":
        custom = data.get("customParameters")
        parameters = ({str(k): str(v) for k, v in custom.items()}
                      if isinstance(custom, dict) else {})
        return Setup(
            session_id=_text(data, "sessionId", required=True),
            call_sid=_text(data, "callSid", required=True),
            account_sid=_text(data, "accountSid", required=True),
            from_number=_text(data, "from"),
            to_number=_text(data, "to"),
            direction=_text(data, "direction"),
            parameters=parameters,
            reconnect=data.get("connectionType") == "reconnect",
            attempt=_integer(data.get("reconnectAttempt")) or 0,
        )
    if kind == "prompt":
        state = data.get("turnState")
        return CallerWords(
            text=_text(data, "voicePrompt", required=True),
            lang=_text(data, "lang"),
            final=data.get("last") is not False,
            turn_state=state if isinstance(state, str) else None,
        )
    if kind == "dtmf":
        digit = _text(data, "digit", required=True).upper()
        if len(digit) != 1 or digit not in KEYS:
            raise ProtocolError("unknown key")
        return KeyPress(digit)
    if kind == "interrupt":
        played = data.get("utteranceUntilInterrupt")
        return Interrupted(played=played if isinstance(played, str) else None,
                           after_ms=_integer(data.get("durationUntilInterruptMs")))
    if kind == "info":
        return RelayInfo(name=_text(data, "name"), value=data.get("value"))
    if kind == "error":
        description = _text(data, "description")
        found = _ERROR_CODE.search(description)
        return RelayError(description=description, code=int(found.group(1)) if found else None)
    return UnknownMessage(kind)


# --------------------------------------------------------------------------
# To Twilio
# --------------------------------------------------------------------------

def text_message(token: str, *, last: bool, interruptible: bool | None = None,
                 preemptible: bool | None = None, lang: str | None = None) -> dict[str, Any]:
    """One piece of speech. The flags and the language count on the first piece of a talk cycle."""
    message: dict[str, Any] = {"type": "text", "token": token, "last": last}
    if interruptible is not None:
        message["interruptible"] = interruptible
    if preemptible is not None:
        message["preemptible"] = preemptible
    if lang:
        message["lang"] = lang
    return message


def language_message(code: str, *, hints: str = "") -> dict[str, Any]:
    """Speak and listen in another language, which must be declared in the TwiML."""
    message: dict[str, Any] = {"type": "language", "ttsLanguage": code,
                               "transcriptionLanguage": code}
    if hints:
        message["hints"] = hints
    return message


def config_message(session: Mapping[str, Any]) -> dict[str, Any]:
    """Session settings, with their TwiML names: {"ignoreBackchannel": True}."""
    if not session:
        raise ValueError("a config message needs at least one setting")
    return {"type": "config", "session": dict(session)}


def end_message(data: Mapping[str, Any]) -> dict[str, Any]:
    """End the session. `data` comes back in the /voice/ended webhook as `HandoffData`."""
    message: dict[str, Any] = {"type": "end"}
    if data:
        message["handoffData"] = json.dumps(dict(data), ensure_ascii=False, sort_keys=True)
    return message
