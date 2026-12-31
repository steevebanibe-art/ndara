"""Response time, measured on the server for every caller turn (design, section 16).

It runs from the caller's final words (or last key) to the first meaningful text sent to Twilio.
The server cannot see how long Twilio took to decide that the caller had finished, nor when the
voice really starts: the live page says so.
"""
from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from .types import AnswerPath, Clock, Reply

LatencyPoint = Literal["input", "request", "first_output", "first_speech", "agent_speaking"]

TARGETS = {
    "median_ms": 1100,                   # ours, input to first_speech
    "twilio_turn_gap_ms": 885,           # published by Twilio, not measured here
    "twilio_mouth_to_ear_ms": 1115,      # published by Twilio, not measured here
}


@dataclass(frozen=True)
class TurnLatency:
    turn: int
    path: AnswerPath
    step_id: str | None
    total_ms: int                        # input -> first_speech
    server_ms: int                       # input -> request; the whole time when no model was used
    model_ms: int                        # request -> first_output
    output_ms: int                       # first_output -> first_speech
    speaking_ms: int | None              # input -> agent_speaking
    filler: bool
    rounds: int                          # model calls in this turn
    tool: str | None
    model: str | None
    fallback: bool
    input_tokens: int                    # all of them, cached or not
    cache_read_tokens: int
    output_tokens: int


class TurnClock:
    """The moments of one caller turn. The first mark of a point wins."""

    def __init__(self, turn: int, clock: Clock) -> None:
        self.turn = turn
        self._clock = clock
        self._marks: dict[str, float] = {}

    def mark(self, point: LatencyPoint, at: float | None = None) -> None:
        """`at`: when it happened, if that was earlier than now."""
        self._marks.setdefault(point, self._clock() if at is None else at)

    def marked(self, point: LatencyPoint) -> bool:
        return point in self._marks

    def elapsed(self) -> float:
        """Seconds since the caller's last word or key."""
        now = self._clock()
        return now - self._marks.get("input", now)

    def _between(self, start: LatencyPoint, end: LatencyPoint) -> int:
        return max(0, round((self._marks[end] - self._marks[start]) * 1000))

    def result(self, *, path: AnswerPath, step_id: str | None, rounds: int, tool: str | None,
               filler: bool, reply: Reply | None) -> TurnLatency | None:
        """The figures of the turn, or None when nothing was said."""
        if not (self.marked("input") and self.marked("first_speech")):
            return None
        total = self._between("input", "first_speech")
        server, model, output = total, 0, 0
        if self.marked("request"):
            server = min(total, self._between("input", "request"))
            model = total - server
            if self.marked("first_output"):
                model = min(model, self._between("request", "first_output"))
                output = total - server - model
        usage = reply.usage if reply else None
        return TurnLatency(
            turn=self.turn, path=path, step_id=step_id, total_ms=total, server_ms=server,
            model_ms=model, output_ms=output,
            speaking_ms=self._between("input", "agent_speaking")
            if self.marked("agent_speaking") else None,
            filler=filler, rounds=rounds, tool=tool, model=reply.model if reply else None,
            fallback=bool(reply and reply.fallback),
            input_tokens=(usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens)
            if usage else 0,
            cache_read_tokens=usage.cache_read_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0)


def _percentile(values: Iterable[int], share: float) -> int | None:
    """Nearest-rank percentile: always a time that was really measured."""
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


class LatencyBook:
    """The last turns of all calls."""

    def __init__(self, window: int = 200) -> None:
        self._turns: deque[TurnLatency] = deque(maxlen=window)

    def add(self, item: TurnLatency) -> None:
        self._turns.append(item)

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for path in ("llm", "rules", "keypad"):
            times = [t.total_ms for t in self._turns if t.path == path]
            out[path] = {"n": len(times), "p50": _percentile(times, 0.5),
                         "p95": _percentile(times, 0.95)}
        tokens = sum(t.input_tokens for t in self._turns)
        out["fillers"] = sum(t.filler for t in self._turns)
        out["second_calls"] = sum(t.rounds > 1 for t in self._turns)
        out["fallbacks"] = sum(t.fallback for t in self._turns)
        out["cache_share"] = (round(sum(t.cache_read_tokens for t in self._turns) / tokens, 3)
                              if tokens else None)
        out["targets"] = dict(TARGETS)
        return out
