"""The live feed of the public page (design, section 17).

A call publishes what happens to it and never waits for the people who watch. The bus keeps the
last events and a picture of the last calls. Each browser reads the events at its own speed; one
that falls too far behind is told to load everything again.

All of it is public. The session and the desk already leave out what must not be shown; `public`
checks once more, whatever they forgot.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from bisect import bisect_right
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..corpus import redact_text
from .types import Emit

FEED_VERSION = 1
MAX_LINES = 40
"""Lines of transcript kept for each call."""
MAX_TURNS = 40
"""Response times kept for each call."""
FAIR_SHARE = 3
"""Streams that a visitor keeps in any case, even when others wait for a place."""


@dataclass(frozen=True)
class LiveEvent:
    seq: int
    ts: str
    call: str | None                     # public reference; None for `limits` and `results`
    type: str
    data: Mapping[str, Any]


class TooManyReaders(Exception):
    """Every place of `EventBus.subscribe` is taken."""


def sse_frame(event: LiveEvent) -> str:
    """One event as a server-sent event."""
    body = json.dumps({"v": FEED_VERSION, "seq": event.seq, "ts": event.ts, "call": event.call,
                       "type": event.type, "data": event.data}, separators=(",", ":"))
    return f"id: {event.seq}\nevent: {event.type}\ndata: {body}\n\n"


def _now() -> str:
    """UTC, with milliseconds: "2027-01-08T10:15:04.120Z"."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")[:-6] + "Z"


# --------------------------------------------------------------------------
# What may be shown
# --------------------------------------------------------------------------

_PRIVATE_KEYS = {"from", "to", "callsid", "sessionid", "callerhash", "token"}
_TWILIO_ID = re.compile(r"\b[A-Z]{2}[0-9a-f]{32}\b")
_MODEL_NAME = re.compile(r"claude-[a-z0-9.-]{1,60}")


def public(value: Any) -> Any:
    """A copy that anyone may see, made of plain JSON values. Never raises."""
    if isinstance(value, Mapping):
        return {str(key): public(item) for key, item in value.items()
                if str(key).lower().replace("_", "") not in _PRIVATE_KEYS}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [public(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, int):
        return value
    text = str(value)
    if _MODEL_NAME.fullmatch(text):
        return text                                    # its date looks like a phone number
    # The caller is promised that their number never appears on the page. They may still say it.
    return redact_text(_TWILIO_ID.sub("[ID]", text), spoken_answer=True)


# --------------------------------------------------------------------------
# The picture of a call
# --------------------------------------------------------------------------
#
# `web/static/live.js` follows the same rules in the browser, from the same events; a test
# compares the two. Nothing is changed in place, so a snapshot stays what it was.

def _begin(event: LiveEvent) -> dict[str, Any]:
    return {"call": event.call, "started_at": event.ts, "language": event.data.get("language"),
            "phase": "opening", "mode": "llm", "consent": None, "question": None, "answers": [],
            "transcript": [], "latency": [], "ended": None}


def _after(call: dict[str, Any], event: LiveEvent) -> dict[str, Any]:
    """The call once this event has happened."""
    data, question = event.data, call["question"]
    same_step = question is not None and question.get("step_id") == data.get("step_id")
    match event.type:
        case "call.phase":
            return {**call, "phase": data.get("phase"), "question": None}
        case "call.language":
            return {**call, "language": data.get("language")}
        case "call.mode":
            return {**call, "mode": data.get("mode")}
        case "call.consent":
            return {**call, "consent": dict(data)}
        case "call.ended":
            return {**call, "ended": dict(data)}
        case "question.asked":
            return {**call,
                    "question": {**data, "refused": question["refused"] if same_step else []}}
        case "caller.said" | "keypad.input" | "agent.said":
            return {**call, "transcript": [*call["transcript"], _line(call, event)][-MAX_LINES:]}
        case "agent.interrupted":
            return {**call, "transcript": _cut(call["transcript"], data)}
        case "answer.recorded" | "answer.corrected":
            return {**call, "answers": _with_answer(call, event)}
        case "answer.rejected" if data.get("gave_up"):
            return {**call, "answers": _with_answer(call, event)}
        case "answer.rejected" if same_step:
            return {**call, "question": {**question,
                                         "refused": [*question["refused"], data.get("reason")]}}
        case "turn.latency":
            return {**call, "latency": [*call["latency"], {**data, "ts": event.ts}][-MAX_TURNS:]}
    return call


def _line(call: dict[str, Any], event: LiveEvent) -> dict[str, Any]:
    """One line of the transcript. `heard` stays None unless the caller cut the agent there."""
    data, question = event.data, call["question"] or {}
    line = {"seq": event.seq, "ts": event.ts, "lang": call["language"], "heard": None}
    if event.type == "agent.said":                     # it may offer the other language
        return {**line, "who": "agent", "kind": data.get("kind"), "text": data.get("text"),
                "step_id": data.get("step_id"), "lang": data.get("language") or line["lang"]}
    if event.type == "keypad.input":
        return {**line, "who": "caller", "kind": "keys", "text": data.get("digits"),
                "step_id": question.get("step_id"), "accepted": bool(data.get("accepted"))}
    return {**line, "who": "caller", "kind": "words", "text": data.get("text"),
            "step_id": question.get("step_id"), "over_speech": bool(data.get("over_speech"))}


def _cut(lines: list[dict[str, Any]], data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The transcript once the caller has cut in.

    `heard` is the beginning of the whole speech, which may cover several lines: an
    acknowledgement, then the question. Lines before the one that was cut were heard in full;
    those after it, not at all.
    """
    heard, cut = data.get("heard"), (data.get("kind"), data.get("step_id"))
    if heard is None or cut[0] is None:
        return lines                                   # private words, or nothing was being said
    first = len(lines)
    while first and lines[first - 1]["who"] == "agent":
        first -= 1
    place, part = first, ""                            # when the caller spoke before these lines
    for n in range(first, len(lines)):
        if (lines[n]["kind"], lines[n]["step_id"]) == cut:
            found = _end_of(heard, lines[n]["text"] or "")
            if len(found) >= len(part):
                place, part = n, found
    return [*lines[:place], *({**line, "heard": "" if n else part}
                              for n, line in enumerate(lines[place:]))]


def _end_of(heard: str, text: str) -> str:
    """The longest beginning of `text` that ends `heard`."""
    sizes = range(min(len(heard), len(text)), 0, -1)
    return next((text[:size] for size in sizes if heard.endswith(text[:size])), "")


def _with_answer(call: dict[str, Any], event: LiveEvent) -> list[dict[str, Any]]:
    """The answers with a new one, or with a question that was given up. The value it replaces is
    kept in `previous`. Answers that no longer apply are marked `dropped`."""
    data, step_id = event.data, event.data.get("step_id")
    before = next((a for a in call["answers"] if a["step_id"] == step_id), None)
    label = data.get("label") or ""
    old = before["label"] if before else data.get("old_label")
    said = None
    if data.get("kind"):
        said = (_last_keys if data.get("method") == "dtmf" else _last_words)(call["transcript"])
    answer = {"step_id": step_id, "kind": data.get("kind") or "unclear", "code": data.get("code"),
              "number": data.get("number"), "label": label, "unit": data.get("unit"),
              "method": data.get("method"), "path": data.get("path"),
              "flags": data.get("flags") or [], "said": said,
              "previous": [*(before["previous"] if before else ()),
                           *([old] if old and old != label else ())],
              "dropped": False, "ts": event.ts}
    dropped = data.get("dropped") or ()
    answers = [{**a, "dropped": True} if a["step_id"] in dropped else a for a in call["answers"]]
    if before is None:
        return [*answers, answer]
    return [answer if a["step_id"] == step_id else a for a in answers]


def _last_keys(lines: Sequence[dict[str, Any]]) -> str | None:
    return next((line["text"] for line in reversed(lines) if line["kind"] == "keys"), None)


def _last_words(lines: Sequence[dict[str, Any]]) -> str | None:
    """What the caller said since the app last asked something. A reply of the model is not a new
    question: "Me and my three kids", "So four, right?", "Yes" is one answer."""
    said: list[str] = []
    for line in reversed(lines):
        if line["who"] == "caller":
            if line["kind"] == "words" and line["text"]:
                said.append(line["text"])
        elif said and line["kind"] not in ("reply", "ack", "filler"):
            break
    return " / ".join(reversed(said)) or None


# --------------------------------------------------------------------------
# The bus
# --------------------------------------------------------------------------

class EventBus:
    """The last events, the last calls, and the browsers that follow them. One event loop."""

    def __init__(self, *, buffer: int = 2000, max_readers: int = 50, keep_calls: int = 20) -> None:
        self._size = buffer
        self._max_readers = max_readers
        self._keep_calls = keep_calls
        # Numbers start from the clock. After a restart, a browser that still holds a number of
        # the earlier process is then recognized, instead of silently missing what happened.
        self._first = time.time_ns() // 1_000_000
        self._seq = self._first
        self._lost = self._first                       # last number that has left the buffer
        self._events: list[LiveEvent] = []
        self._calls: dict[str, dict[str, Any]] = {}    # oldest first
        self._erased: set[str] = set()
        self._readers: dict[_Reader, None] = {}        # oldest first

    def publish(self, type: str, data: dict[str, Any], *, call: str | None = None) -> LiveEvent:
        """Make an event public. Never waits for a reader. Nothing more is shown of a call that
        was erased."""
        if call in self._erased:
            return LiveEvent(self._seq, _now(), call, type, {})
        self._seq += 1
        event = LiveEvent(self._seq, _now(), call, type, public(data or {}))
        if call is not None:
            self._follow(call, event)
        self._events.append(event)
        if len(self._events) > self._size:
            self._lost = self._events.pop(0).seq
        for reader in self._readers:
            reader.wake.set()
        return event

    def for_call(self, call: str) -> Emit:
        """`publish`, bound to one call."""
        def emit(type: str, data: dict[str, Any]) -> None:
            self.publish(type, data, call=call)

        return emit

    def subscribe(self, since: int | None = None, *, visitor: str = ""
                  ) -> AbstractAsyncContextManager[AsyncIterator[LiveEvent]]:
        """The events after `since` (0: all of them; None: from now on), then the new ones.

        A `resync` comes first when some of them are gone. `anext` can be cancelled without
        losing an event, so the server may use `asyncio.wait_for` to know when to send its
        comment line. Raises TooManyReaders, here or on entering the context, when it is full.

        `visitor` is who asks, "" when unknown. Nobody can keep the others out by opening many
        streams: once every place is taken, the one who holds the most gives back the oldest, and
        that stream ends (StopAsyncIteration).
        """
        self._make_room(visitor, only_check=True)
        return _Reader(self, self._seq if since is None else since or self._first, visitor)

    @property
    def seq(self) -> int:
        """Number of the last event."""
        return self._seq

    def state(self) -> dict[str, Any]:
        """`seq` and `calls` of the snapshot: the last calls, newest first."""
        return {"seq": self._seq, "calls": list(reversed(self._calls.values()))}

    # -- inside --

    def _follow(self, call: str, event: LiveEvent) -> None:
        if event.type == "call.started":
            self._calls[call] = _begin(event)
            if len(self._calls) > self._keep_calls:
                del self._calls[next(iter(self._calls))]
        elif event.type == "call.erased":
            self._erased.add(call)
            self._calls.pop(call, None)
            # The results quote the last open answers, so earlier ones may hold these words too.
            self._events = [e for e in self._events if e.call != call and e.type != "results"]
        elif call in self._calls:
            self._calls[call] = _after(self._calls[call], event)

    def _make_room(self, visitor: str, *, only_check: bool = False) -> None:
        if len(self._readers) < self._max_readers:
            return
        (greedy, places), = Counter(r.visitor for r in self._readers).most_common(1) or [("", 0)]
        if greedy == visitor or places <= FAIR_SHARE:
            raise TooManyReaders(f"{self._max_readers} readers at most")
        if not only_check:
            next(r for r in self._readers if r.visitor == greedy).drop()

    def _next(self, seq: int) -> LiveEvent | None:
        """The first event after this number, or None when there is none yet."""
        if not self._lost <= seq <= self._seq:
            return LiveEvent(self._seq, _now(), None, "resync", {})
        place = bisect_right(self._events, seq, key=lambda event: event.seq)
        return self._events[place] if place < len(self._events) else None


class _Reader:
    """One browser: a bookmark in the buffer of the bus. Nothing is copied for it, so a slow
    reader costs nothing, and what is erased from the buffer is erased for everyone."""

    def __init__(self, bus: EventBus, seq: int, visitor: str) -> None:
        self._bus = bus
        self._seq = seq                                # last event read
        self._dropped = False
        self.visitor = visitor
        self.wake = asyncio.Event()

    async def __aenter__(self) -> AsyncIterator[LiveEvent]:
        self._bus._make_room(self.visitor)
        self._bus._readers[self] = None
        return self

    async def __aexit__(self, *_: object) -> None:
        self._bus._readers.pop(self, None)

    def __aiter__(self) -> AsyncIterator[LiveEvent]:
        return self

    async def __anext__(self) -> LiveEvent:
        while not self._dropped:
            event = self._bus._next(self._seq)
            if event is not None:
                self._seq = event.seq
                return event
            self.wake.clear()
            await self.wake.wait()
        raise StopAsyncIteration

    def drop(self) -> None:
        """Give this place to someone else."""
        self._bus._readers.pop(self, None)
        self._dropped = True
        self.wake.set()
