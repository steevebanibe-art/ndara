"""Types that cross a border between two parts of the voice line (design, section 20.1).

Standard library only. Everything here is plain data, plus the small protocols that tests
replace with fakes (the model, the socket, the timers).
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Literal, Protocol, Union

Clock = Callable[[], float]
"""Monotonic seconds, injected so that tests control time."""

Lang = Literal["en", "fr"]
Phase = Literal["opening", "consent", "interview", "wrap_up", "closing", "closed"]
Floor = Literal["listening", "thinking", "speaking"]
AnswerPath = Literal["llm", "rules", "keypad"]
AnswerKind = Literal["option", "number", "words", "dont_know", "refused"]
SpeechKind = Literal["announcement", "consent", "question", "ack", "reply", "why",
                     "notice", "filler", "closing"]
CloseReason = Literal["completed", "refused", "stopped", "erased", "hangup", "silence",
                      "max_duration", "error", "restart"]

Emit = Callable[[str, dict[str, Any]], None]
"""(event type, data), already bound to one call."""


# --------------------------------------------------------------------------
# The call and the caller
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CallInfo:
    call_ref: str            # "c_" + 8 random characters; the only id shown outside
    call_sid: str
    session_id: str
    caller_hash: str
    language: Lang
    demo: bool


@dataclass(frozen=True)
class Utterance:
    """One final transcript. Partial transcripts never become an Utterance."""

    text: str
    language: Lang
    at: float                # clock() on arrival
    over_speech: bool = False


@dataclass(frozen=True)
class Heard:
    """What the caller said about the open question: the evidence window of section 9."""

    step_id: str | None
    utterances: tuple[Utterance, ...] = ()
    question_fraction: float = 1.0       # largest share of this question played so far, 0 to 1
    asked_at: str | None = None          # ISO time of the first asking
    asked_clock: float | None = None
    probes: int = 0                      # clarifications by the agent since the question was asked

    def text(self) -> str:
        """The caller's words, utterances joined with " / "."""
        return " / ".join(u.text for u in self.utterances)

    def last(self) -> Utterance | None:
        return self.utterances[-1] if self.utterances else None

    def duration_ms(self) -> int | None:
        """From the first asking to the last words."""
        last = self.last()
        if last is None or self.asked_clock is None:
            return None
        return max(0, int((last.at - self.asked_clock) * 1000))


# --------------------------------------------------------------------------
# Questions, answers, decisions
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class OpenQuestion:
    step_id: str
    type: str                            # single_choice | yes_no | numeric | open_short
    text: str
    short_text: str                      # text_court, or text when there is none
    options: tuple[dict[str, Any], ...]  # {"code", "dtmf", "label"}
    unit: str | None
    minimum: float | None
    maximum: float | None
    position: int                        # from 1
    total: int


@dataclass(frozen=True)
class Proposal:
    step_id: str
    kind: AnswerKind
    option: str | None = None
    number: float | None = None
    quote: str = ""                      # the model's `heard`


@dataclass(frozen=True)
class AnswerView:
    step_id: str
    kind: AnswerKind
    code: str
    number: float | None
    label: str                           # for people, in the language of the call
    unit: str | None
    method: str                          # voice | dtmf
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeskReply:
    """What the engine decided after one request."""

    ok: bool
    reason: str = ""                     # refusal code of sections 8 and 9
    detail: str = ""                     # one sentence for the model, never spoken
    question: OpenQuestion | None = None  # what must be asked now; None when nothing is left
    same_question: bool = False
    finished: bool = False
    recorded: AnswerView | None = None
    previous: AnswerView | None = None   # corrections only
    reopened: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    closing_text: str = ""               # thanks or refusal_ack, when the interview is over


@dataclass(frozen=True)
class SpokenItem:
    kind: SpeechKind
    text: str
    step_id: str | None = None
    interruptible: bool = True
    preemptible: bool = False
    language: Lang | None = None         # None: language of the call


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]                # not validated yet


@dataclass(frozen=True)
class ToConfirm:
    """A value that the app reads back to the caller: a plain yes records it."""

    proposal: Proposal
    correction: bool = False


@dataclass(frozen=True)
class ToolOutcome:
    result: str                          # text of the tool_result
    is_error: bool = False
    needs_model: bool = False            # True: call the model again now
    speech: tuple[SpokenItem, ...] = ()  # spoken by the app as one turn, before any new model call
    window: Heard | None = None          # evidence window from now on; None: start an empty one
    reply: DeskReply | None = None
    language: Lang | None = None         # the call changes language
    close: CloseReason | None = None     # the call ends after `speech`
    asks: bool = False                   # `speech` asks something else than the open question
    to_confirm: ToConfirm | None = None  # what it asks, when that is a value read back


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(self.input_tokens + other.input_tokens,
                     self.output_tokens + other.output_tokens,
                     self.cache_read_tokens + other.cache_read_tokens,
                     self.cache_write_tokens + other.cache_write_tokens)


# --------------------------------------------------------------------------
# What the agent sends to the session
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SpeechDelta:
    text: str


@dataclass(frozen=True)
class ToolStarted:
    name: str


@dataclass(frozen=True)
class StillWorking:
    """The model is at work and has nothing to say yet (it thinks, or writes a tool call). Only
    the agent sees it: a request that gives signs of life is slow, not lost."""


@dataclass(frozen=True)
class Reply:
    """A complete model message. Not in the history until `History.commit`."""

    content: tuple[Any, ...]             # blocks as returned; only agent.py looks inside
    text: str
    tool_call: ToolCall | None           # first tool call
    extra_tool_ids: tuple[str, ...]      # other tool calls, to be answered with an error
    stop_reason: str
    usage: Usage
    model: str                           # the model that really answered
    fallback: bool


@dataclass(frozen=True)
class ReplyFailed:
    reason: Literal["refusal", "timeout", "connection", "overloaded", "api_error", "incomplete"]
    usage: Usage = Usage()


AgentEvent = Union[SpeechDelta, ToolStarted, Reply, ReplyFailed]


# --------------------------------------------------------------------------
# Borders that tests replace with fakes
# --------------------------------------------------------------------------

class LLMError(Exception):
    """A request to the model failed. `reason`: timeout | connection | overloaded | api_error |
    incomplete. `detail` is for the log: a status code or a class name, never content."""

    def __init__(self, reason: str = "api_error", detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class LLMStream(Protocol):
    def __aiter__(self) -> AsyncIterator[
        Union[StillWorking, SpeechDelta, ToolStarted, Reply]]: ...


class LLMClient(Protocol):
    def stream(self, request: dict[str, Any]) -> AbstractAsyncContextManager[LLMStream]:
        """Leaving the context closes the HTTP stream. Errors are LLMError."""
        ...

    async def prewarm(self, request: dict[str, Any]) -> Usage | None: ...


class RelayClosed(Exception):
    """The socket is gone. `code` is the WebSocket close code."""

    def __init__(self, code: int = 1006) -> None:
        super().__init__(f"relay socket closed ({code})")
        self.code = code


class RelaySocket(Protocol):
    async def receive(self) -> str: ...                         # raises RelayClosed
    async def send(self, message: dict[str, Any]) -> None: ...  # raises RelayClosed
    async def close(self, code: int = 1000) -> None: ...


@dataclass(frozen=True)
class TimerFired:
    name: str
    """silence | after_cut | digits | filler | hold | playback | warning | deadline |
    voice_off (Twilio says that the voice has stopped) | hard_stop (the call ends here, whatever
    is going on) | grace (waiting for a new socket) | resume (waiting for replayed events)"""


class Timers(Protocol):
    def start(self, name: str, seconds: float) -> None: ...     # restarts the timer of that name
    def cancel(self, name: str) -> None: ...
