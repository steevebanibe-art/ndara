"""Who may call, and how much (design, section 18).

Standard library only. The counters live in memory. Two log lines per call, one when it is taken
and one when it is over, let the next process start from the right figures. They hold the hash of
the number and what the call cost, nothing else, and are deleted after 24 hours: no limit looks
further back, and a caller who has their answers deleted leaves no trace here either.
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..storage import Store
from .config import VoiceSettings
from .types import Usage

PLACE_S = 15.0
"""A place reserved in the webhook waits this long for its socket."""
AFTER_LIMIT_S = 120.0
"""No call lasts this long after its time limit. A place older than that was lost by a bug, and is
given back."""

HOUR_S = 3600.0
DAY_S = 86400.0

COUNTS_AFTER_S = 20.0
"""A call counts toward the daily total once the caller has agreed to take part, or when it has
lasted this long. Otherwise, a few phones that hang up at once could close the line for everyone.
What a short call costs still counts."""

HIDDEN = "hidden"
HIDDEN_SHARE = 2
"""All the callers who hide their number share one counter, with this many times the allowance.
With the default limits, their longest calls cost less than the daily budget: one of them cannot
close the line for the others."""

SPOKEN_REFUSALS = 3
"""How often the same caller hears, in an hour, why the line does not take their call. After that
they are rejected: an answered call is billed, even when it only says no."""

CALL_TAKEN = "voice_call_taken"
CALL_OVER = "voice_call_over"

TWILIO_USD_PER_MINUTE = 0.0785           # 0.0085 for the call and 0.07 for ConversationRelay
REFUSAL_USD = 0.0085                     # a few words that say no: one minute of the call alone

_USD_PER_MILLION_TOKENS = {
    # Model: input, cache write, cache read, output. Price list read on 28 December 2026:
    # https://platform.claude.com/docs/en/about-claude/pricing
    "claude-opus-5-6": (4.0, 5.0, 0.20, 20.0),
    "claude-sonnet-5-6": (2.0, 2.5, 0.10, 10.0),
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
}
_OTHER_MODEL = (10.0, 12.5, 1.0, 50.0)
"""The highest prices of the current models: with a model we do not know, stop early, not late."""


@dataclass(frozen=True)
class Admission:
    ok: bool
    reason: str = ""    # disabled | busy | caller_hour | caller_day | day_total | budget
    spoken: bool = False                 # the caller may hear why. Otherwise, reject the call


@dataclass
class _Place:
    since: float
    attached: bool = False               # its socket has arrived
    counted: bool = False                # in the daily total


def _phone_usd(seconds: float) -> float:
    """Twilio counts whole minutes, and one at least."""
    return max(1, math.ceil(seconds / 60)) * TWILIO_USD_PER_MINUTE


def _model_usd(model: str, usage: Usage) -> float:
    price = next((p for name, p in _USD_PER_MILLION_TOKENS.items() if model.startswith(name)),
                 _OTHER_MODEL)
    tokens = (usage.input_tokens, usage.cache_write_tokens, usage.cache_read_tokens,
              usage.output_tokens)
    return sum(count * usd for count, usd in zip(tokens, price)) / 1_000_000


def _day(at: float) -> int:
    """Number of the UTC day."""
    return int(at // DAY_S)


class CallGate:
    """Decides whether a call is taken, and counts what it costs.

    `admit` and `release` write to the database: the server calls them in a thread. The other
    methods only touch memory, and can be called while someone is speaking. `now` gives seconds
    since 1970.
    """

    def __init__(self, settings: VoiceSettings, store: Store, *,
                 now: Callable[[], float]) -> None:
        self._settings = settings
        self._store = store
        self._now = now
        self._lock = threading.Lock()                  # for memory only, never held while writing
        self._places: dict[str, _Place] = {}           # by CallSid
        self._taken: list[tuple[float, str]] = []      # time and caller, over the last 24 hours
        self._told: list[tuple[float, str]] = []       # refusals that were spoken, for an hour
        self._counted: list[float] = []                # when the calls of the daily total began
        self._spent_day = _day(now())
        self._spent = 0.0                              # USD on that day, calls in progress left out
        self._not_logged = 0.0                         # USD of model use since the last log line
        self._rebuild()

    # ---------- one call ----------

    def admit(self, call_sid: str, caller_hash: str, *, hidden: bool = False) -> Admission:
        """Take the call and reserve a place for it, or say why not."""
        caller, share = (HIDDEN, HIDDEN_SHARE) if hidden else (caller_hash, 1)
        with self._lock:
            now = self._now()
            known = self._places.get(call_sid)
            if known is not None and self._held(known, now):
                return Admission(True)                 # Twilio asks a second time: same place
            reason = self._refusal(caller, share, now)
            if reason:
                return Admission(False, reason, self._may_hear(reason, caller, share, now))
            self._places[call_sid] = _Place(now)
            self._taken.append((now, caller))
        self._store.log(CALL_TAKEN, t=round(now, 3), caller=caller)
        return Admission(True)

    def attached(self, call_sid: str) -> bool:
        """The socket of the call has arrived. False when it comes too late: the place may be
        someone else's by now."""
        with self._lock:
            place = self._places.get(call_sid)
            if place is None or not self._held(place, self._now()):
                return False
            place.attached = True
            return True

    def agreed(self, call_sid: str) -> None:
        """The caller takes part in the survey: the call counts toward the daily total."""
        with self._lock:
            place = self._places.get(call_sid)
            if place is not None:
                self._count(place)

    def release(self, call_sid: str, *, duration_s: float = 0.0) -> None:
        """The call is over, or never began. A second call does nothing."""
        with self._lock:
            place = self._places.pop(call_sid, None)
            if place is None:
                return
            if duration_s >= COUNTS_AFTER_S:
                self._count(place)
            now, usd = self._now(), _phone_usd(duration_s)
            self._charge(now, usd)
            usd, self._not_logged = usd + self._not_logged, 0.0
        self._store.log(CALL_OVER, t=round(now, 3), usd=round(usd, 6),
                        counted=round(place.since, 3) if place.counted else None)

    def add_usage(self, model: str, usage: Usage) -> None:
        """Tokens of one request to the model. They reach the log with the end of a call."""
        usd = _model_usd(model, usage)
        with self._lock:
            self._charge(self._now(), usd)
            self._not_logged += usd

    def forget_old(self) -> None:
        """Delete the log lines that no limit needs any more. They hold the hash of a number."""
        self._store.forget_events((CALL_TAKEN, CALL_OVER), self._a_day_ago())

    # ---------- figures ----------

    def view(self) -> dict[str, Any]:
        """Data of the `limits` event. `closed` says why no call is taken until midnight UTC."""
        with self._lock:
            now = self._now()
            return {"active": self._active(now), "max_concurrent": self._settings.max_concurrent,
                    "calls_today": self._calls_today(now),
                    "max_calls_day": self._settings.calls_per_day,
                    "closed": self._closed_today(now) or None}

    def spent_today(self) -> float:
        """Estimated USD since midnight UTC, the calls in progress included."""
        with self._lock:
            return self._spent_until(self._now())

    # ---------- with the lock held ----------

    def _refusal(self, caller: str, share: int, now: float) -> str:
        """Someone who calls too often is told apart first: rejecting them costs nothing. "Busy"
        comes last, because it asks the caller to try again in a few minutes."""
        limits = self._settings
        if not limits.enabled:
            return "disabled"
        self._taken = [(at, who) for at, who in self._taken if now - at < DAY_S]
        theirs = [at for at, who in self._taken if who == caller]
        if sum(now - at < HOUR_S for at in theirs) >= share * limits.calls_per_number_hour:
            return "caller_hour"
        if len(theirs) >= share * limits.calls_per_number_day:
            return "caller_day"
        if closed := self._closed_today(now):
            return closed
        if self._active(now) >= limits.max_concurrent:
            return "busy"
        return ""

    def _closed_today(self, now: float) -> str:
        if self._spent_until(now) >= self._settings.daily_budget_usd:
            return "budget"
        if self._calls_today(now) >= self._settings.calls_per_day:
            return "day_total"
        return ""

    def _may_hear(self, reason: str, caller: str, share: int, now: float) -> bool:
        """Whether to answer a call only to say no. Never when the line is off or the money is
        spent, and a few times per caller otherwise. Saying it is paid for like the rest."""
        if reason not in ("busy", "day_total"):
            return False
        self._told = [(at, who) for at, who in self._told if now - at < HOUR_S]
        if sum(who == caller for _, who in self._told) >= share * SPOKEN_REFUSALS:
            return False
        self._told.append((now, caller))
        self._charge(now, REFUSAL_USD)
        self._not_logged += REFUSAL_USD
        return True

    def _longest(self, place: _Place) -> float:
        return self._settings.max_call_s + AFTER_LIMIT_S if place.attached else PLACE_S

    def _held(self, place: _Place, now: float) -> bool:
        return now - place.since <= self._longest(place)

    def _active(self, now: float) -> int:
        return sum(self._held(place, now) for place in self._places.values())

    def _count(self, place: _Place) -> None:
        if not place.counted:
            place.counted = True
            self._counted.append(place.since)

    def _calls_today(self, now: float) -> int:
        self._counted = [at for at in self._counted if _day(at) >= _day(now)]
        return len(self._counted)

    def _charge(self, now: float, usd: float) -> None:
        if _day(now) != self._spent_day:
            self._spent_day, self._spent = _day(now), 0.0
        self._spent += usd

    def _spent_until(self, now: float) -> float:
        # A place that was lost still has its cost, until someone gives it back.
        running = sum(_phone_usd(min(now - place.since, self._longest(place)))
                      for place in self._places.values())
        return running + (self._spent if _day(now) == self._spent_day else 0.0)

    # ---------- after a restart ----------

    def _a_day_ago(self) -> str:
        # The database stamps its lines with the real clock, and `now` may be another one in a
        # test: go back generously here, then trust the time written in each line.
        at = max(0.0, min(self._now(), time.time()) - DAY_S)
        return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")

    def _rebuild(self) -> None:
        """Read back the calls that an earlier process took."""
        now = self._now()
        self.forget_old()
        unfinished = 0
        for line in self._store.events_since(self._a_day_ago(), (CALL_TAKEN, CALL_OVER)):
            data = line["payload"]
            today = _day(data["t"]) == _day(now)
            if line["kind"] == CALL_TAKEN:
                self._taken.append((data["t"], data["caller"]))
                unfinished += today
            elif today:
                self._charge(now, data["usd"])
                unfinished -= 1
            if data.get("counted"):
                self._counted.append(data["counted"])
        # A call without a last line ended with the process, at an unknown time: count it, and the
        # longest that it can have lasted.
        self._counted += [now] * max(0, unfinished)
        self._charge(now, max(0, unfinished) * _phone_usd(self._settings.max_call_s))
