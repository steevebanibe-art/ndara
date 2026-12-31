"""Fakes for the tests of the voice line. No network, no environment, nothing to install.

- `FakeClock` and `FakeTimers`: time moves only when a test says so.
- `FakeSocket` and `FakeCaller`: Twilio and the person on the phone. The caller hears the text at
  a given speed, can cut in, and checks every message the app sends.
- `FakeLLM`: the model. It plays a script of replies, delays and errors, and checks every request.
- `OfflineModel`: a small set of rules in the place of the model, for free conversations.
- `Call`: a whole call, with the real session, desk, tools, agent and engine between the fakes.

The fakes write down what is wrong in `problems` instead of raising: the session survives an
unexpected error on purpose, and would hide it. `Call` fails at the end when a list is not empty.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import hmac
import itertools
import json
import logging
import re
import sys
import unittest
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ndara.coding import RulesCoder  # noqa: E402
from ndara.engine import InterviewEngine  # noqa: E402
from ndara.questionnaire import Questionnaire  # noqa: E402
from ndara.storage import Store  # noqa: E402
from ndara.voice import evidence  # noqa: E402
from ndara.voice.agent import InterviewAgent  # noqa: E402
from ndara.voice.config import VoiceSettings  # noqa: E402
from ndara.voice.events import EventBus  # noqa: E402
from ndara.voice.interview import InterviewDesk  # noqa: E402
from ndara.voice.latency import LatencyBook  # noqa: E402
from ndara.voice.prompts import APP_NOTE_OPENING  # noqa: E402
from ndara.voice.session import CallSession, SessionEnd  # noqa: E402
from ndara.voice.tools import TOOLS, ToolRunner  # noqa: E402
from ndara.voice.types import (  # noqa: E402
    CallInfo,
    LLMError,
    RelayClosed,
    Reply,
    SpeechDelta,
    TimerFired,
    ToolCall,
    ToolStarted,
    Usage,
)

# Numbers reserved for fiction, and ids that are not real ones.
CALLER = "+12025550123"
FRENCH_CALLER = "+237600000000"
LINE = "+12025550199"
CALL_SID = "CA" + "12ab" * 8
SESSION_SID = "VX" + "34cd" * 8
ACCOUNT_SID = "AC" + "56ef" * 8
AUTH_TOKEN = "test-auth-token"
PUBLIC_URL = "https://voice.example.test"

FOOD_PULSE = ROOT / "data" / "questionnaires" / "voice" / "food_pulse.json"
USAGE = Usage(input_tokens=60, output_tokens=40, cache_read_tokens=3000, cache_write_tokens=50)


def make_settings(**changes: Any) -> VoiceSettings:
    """Complete settings that owe nothing to the environment."""
    values = {"public_url": PUBLIC_URL, "account_sid": ACCOUNT_SID, "auth_token": AUTH_TOKEN,
              "salt": "test-salt", "questionnaire_path": str(FOOD_PULSE), "db_path": ":memory:"}
    return VoiceSettings(**{**values, **changes})


class VoiceTestCase(unittest.IsolatedAsyncioTestCase):
    """Without the debug mode of the event loop, which makes a whole call ten times slower."""

    async def asyncSetUp(self) -> None:
        asyncio.get_running_loop().set_debug(False)


def food_pulse() -> Questionnaire:
    return Questionnaire.load(FOOD_PULSE)


def sign(url: str, form: dict[str, str] | None = None, *, token: str = AUTH_TOKEN) -> str:
    """The signature as Twilio documents it, written here a second time on purpose."""
    text = url + "".join(f"{name}{value}" for name, value in sorted((form or {}).items()))
    return base64.b64encode(hmac.new(token.encode(), text.encode(), hashlib.sha1).digest()).decode()


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTimers:
    """The timers of one session. They ring when a test fires them."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self._ring: Callable[[TimerFired], None] = lambda event: None
        self.due: dict[str, float] = {}

    def __call__(self, ring: Callable[[TimerFired], None]) -> FakeTimers:
        self._ring = ring
        return self

    def start(self, name: str, seconds: float) -> None:
        self.due[name] = self._clock() + max(0.0, seconds)

    def cancel(self, name: str) -> None:
        self.due.pop(name, None)

    def fire(self, name: str) -> None:
        del self.due[name]
        self._ring(TimerFired(name))

    def next(self) -> tuple[float, str] | None:
        """The first timer to ring: when, and its name."""
        return min(((at, name) for name, at in self.due.items()), default=None)


# --------------------------------------------------------------------------
# Socket
# --------------------------------------------------------------------------

class FakeSocket:
    """The app's side of a ConversationRelay socket."""

    def __init__(self, on_send: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.on_send = on_send
        self.on_lose: Callable[[], None] | None = None
        self.sent: list[dict[str, Any]] = []
        self.closed_with: int | None = None            # by the app
        self._gone: int | None = None                  # by Twilio
        self.too_late = 0                              # messages sent after that
        self._inbox: asyncio.Queue[Any] = asyncio.Queue()
        self._reading = False

    # -- the test --

    @property
    def lost(self) -> bool:
        return self._gone is not None

    def put(self, message: dict[str, Any] | str) -> None:
        if self.lost:
            raise AssertionError(f"the connection is closed: nothing can come any more ({message})")
        self._inbox.put_nowait(message if isinstance(message, str) else json.dumps(message))

    def lose(self, code: int = 1006) -> None:
        """The socket closes, once everything already sent has been read."""
        if self._gone is None:
            self._gone = code
            self._inbox.put_nowait(RelayClosed(code))
            if self.on_lose is not None:
                self.on_lose()

    async def read(self) -> None:
        """Wait until the app has read everything."""
        await self._inbox.join()

    # -- the app --

    async def receive(self) -> str:
        if self._reading:                              # the message before this one is handled
            self._inbox.task_done()
            self._reading = False
        message = await self._inbox.get()
        if isinstance(message, RelayClosed):
            self._inbox.task_done()
            raise message
        self._reading = True
        return message

    async def send(self, message: dict[str, Any]) -> None:
        if self._gone is not None:
            self.too_late += 1
            raise RelayClosed(self._gone)
        message = json.loads(json.dumps(message))      # as it goes on the wire
        self.sent.append(message)
        if self.on_send is not None:
            self.on_send(message)

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code


# --------------------------------------------------------------------------
# Twilio and the caller
# --------------------------------------------------------------------------

_FIELDS = {                                            # required, optional
    "text": ({"type", "token", "last"}, {"lang", "interruptible", "preemptible"}),
    "language": ({"type", "ttsLanguage", "transcriptionLanguage"}, {"hints"}),
    "config": ({"type", "session"}, set()),
    "end": ({"type"}, {"handoffData"}),
}
_NOT_SPEAKABLE = re.compile(r"[*_#`~|^\\\[\]<>{}]|https?://|www\.")
_OKAY = {"okay", "ok", "yeah", "mm-hmm", "uh-huh", "right", "sure", "d'accord", "oui", "ouais"}


@dataclass
class Cycle:
    """One talk cycle: what Twilio plays as a whole."""

    lang: str
    interruptible: bool
    preemptible: bool
    starts_at: float
    ends_at: float
    text: str = ""
    complete: bool = False
    cut_at: int | None = None                          # characters played, when it was stopped
    reported: bool = False
    voice: str = ""                                    # last state of the voice that was reported

    @property
    def played(self) -> str:
        return self.text if self.cut_at is None else self.text[:self.cut_at].rstrip()


class FakeCaller:
    """Twilio and the person on the phone, on the other side of the socket.

    `reports`: Twilio also says what it has just played. `voice_events`: it says when the voice
    starts and stops. The content of these messages is not documented, so the app must work with
    and without them.
    """

    def __init__(self, socket: FakeSocket, clock: FakeClock, *, speed: float = 14.0,
                 reports: bool = False, voice_events: bool = False) -> None:
        self.clock, self.speed = clock, speed
        self.reports, self.voice_events = reports, voice_events
        self.cycles: list[Cycle] = []
        self.problems: list[str] = []
        self.language = "en-US"
        self.ignores_okay = False
        self.goodbye: dict[str, Any] | None = None     # the data of the `end` message
        self.reconnected = False
        self.connect(socket)

    def connect(self, socket: FakeSocket) -> None:
        """The first socket, or a new one after a lost connection: Twilio forgets its speech."""
        self._stop_all()
        for cycle in self.cycles:
            cycle.complete = cycle.reported = True
            cycle.voice = "off"
        self.reconnected = bool(self.cycles)
        self.socket = socket
        socket.on_send, socket.on_lose = self._hear, self._stop_all

    # -- listening --

    def _hear(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind not in _FIELDS:
            self.problems.append(f"unknown message type {kind}")
            return
        required, optional = _FIELDS[kind]
        if missing := required - set(message):
            self.problems.append(f"{kind}: missing {sorted(missing)}")
            return
        if unknown := set(message) - required - optional:
            self.problems.append(f"{kind}: undocumented {sorted(unknown)}")
        if self.goodbye is not None:
            self.problems.append(f"{kind} sent after end")
        getattr(self, f"_{kind}")(message)

    def _text(self, message: dict[str, Any]) -> None:
        now, token = self.clock(), message["token"]
        if _NOT_SPEAKABLE.search(token):
            self.problems.append(f"not speakable: {token!r}")
        cycle = self.cycles[-1] if self.cycles and not self.cycles[-1].complete else None
        if cycle is None:
            if not token.strip():
                self.problems.append("an empty text outside a talk cycle")
                return
            self._make_room()
            start = max(now, self.ends_at() or now)
            cycle = Cycle(message.get("lang", self.language), message.get("interruptible", True),
                          message.get("preemptible", False), start, start)
            self.cycles.append(cycle)
        elif {"lang", "interruptible", "preemptible"} & set(message):
            self.problems.append("flags on a later piece of a talk cycle")
        cycle.text += token
        cycle.ends_at = max(cycle.ends_at, now) + len(token) / self.speed
        cycle.complete = message["last"]

    def _make_room(self) -> None:
        """A new talk cycle replaces what comes just before it, when that is preemptible."""
        for cycle in reversed(self.cycles):
            if cycle.cut_at is not None or cycle.ends_at <= self.clock() or not cycle.preemptible:
                return
            self._stop(cycle)

    def _language(self, message: dict[str, Any]) -> None:
        """It counts for the next texts. Twilio does not say that it stops the voice."""
        self.language = message["ttsLanguage"]

    def _config(self, message: dict[str, Any]) -> None:
        self.ignores_okay = message["session"].get("ignoreBackchannel", self.ignores_okay)

    def _end(self, message: dict[str, Any]) -> None:
        if self.playing():
            self.problems.append("the call ends in the middle of a sentence")
        self.goodbye = json.loads(message.get("handoffData", "{}"))
        self.socket.lose(1000)

    # -- the voice --

    def playing(self) -> Cycle | None:
        now = self.clock()
        return next((c for c in self.cycles
                     if c.cut_at is None and c.starts_at <= now < c.ends_at), None)

    def ends_at(self) -> float | None:
        """When the voice will be over, or None when nothing is being said."""
        last = max((c.ends_at for c in self.cycles if c.cut_at is None), default=0.0)
        return last if last > self.clock() else None

    def next_report(self) -> float | None:
        """When Twilio will next say something about the voice."""
        if self.socket.lost:
            return None
        return min((at for c in self.cycles for at, _ in self._news(c)), default=None)

    def report(self) -> None:
        for cycle in self.cycles:
            for at, what in self._news(cycle):
                if at > self.clock():
                    continue
                if what == "played":
                    cycle.reported = True
                    self.socket.put({"type": "info", "name": "tokensPlayed", "value": cycle.text})
                else:
                    cycle.voice = what
                    self.socket.put({"type": "info", "name": "agentSpeaking", "value": what})

    def _news(self, cycle: Cycle) -> list[tuple[float, str]]:
        """What Twilio has still to say about this talk cycle, and when."""
        news = []
        if self.reports and cycle.complete and cycle.cut_at is None and not cycle.reported:
            news.append((cycle.ends_at, "played"))
        if self.voice_events and not cycle.voice and cycle.starts_at < cycle.ends_at:
            news.append((cycle.starts_at, "on"))
        elif cycle.voice == "on" and (cycle.complete or cycle.cut_at is not None):
            news.append((cycle.ends_at, "off"))
        return news

    def _stop(self, cycle: Cycle) -> str:
        """Returns the words that were played, without the one in progress."""
        size = max(0, int((self.clock() - cycle.starts_at) * self.speed))
        if size < len(cycle.text) and not cycle.text[size].isspace():
            size = cycle.text.rfind(" ", 0, size) + 1
        cycle.cut_at, cycle.ends_at = min(size, len(cycle.text)), min(cycle.ends_at, self.clock())
        return cycle.played

    def _stop_all(self) -> None:
        for cycle in self.cycles:
            if cycle.cut_at is None and cycle.ends_at > self.clock():
                self._stop(cycle)

    # -- speaking --

    def _cut_in(self, words: str) -> bool:
        """Make the voice stop, if it can be stopped. False when Twilio keeps the words."""
        cycle = self.playing()
        if cycle is None or not cycle.interruptible:
            return True
        if self.ignores_okay and words.lower().strip(" .,!") in _OKAY:
            return False
        played, lasted = self._stop(cycle), self.clock() - cycle.starts_at
        self._stop_all()
        self.socket.put({"type": "interrupt", "utteranceUntilInterrupt": played,
                         "durationUntilInterruptMs": round(lasted * 1000)})
        return True

    def say(self, words: str, *, lang: str | None = None) -> None:
        if self._cut_in(words):
            self.socket.put({"type": "prompt", "voicePrompt": words, "last": True,
                             "lang": lang or self.language, "turnState": "end"})

    def begin(self, words: str = "") -> None:
        """The beginning of a sentence, or a mere noise when there is no word."""
        if self._cut_in(words) and words:
            self.socket.put({"type": "prompt", "voicePrompt": words, "last": False,
                             "lang": self.language, "turnState": "interim"})

    def press(self, key: str) -> None:
        cycle = self.playing()
        if cycle is not None and cycle.interruptible:
            self._stop_all()
        self.socket.put({"type": "dtmf", "digit": key})

    def hang_up(self) -> None:
        self.socket.lose(1000)


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------

_numbers = itertools.count(1)


def _reply(blocks: Sequence[dict[str, Any]], stop: str, **more: Any) -> Reply:
    """A reply as the API returns it, with the thinking block that always comes first."""
    content = ({"type": "thinking", "thinking": "", "signature": f"signature-{next(_numbers)}"},
               *blocks)
    calls = [b for b in blocks if b["type"] == "tool_use"]
    return Reply(**{
        "content": content, "text": "".join(b["text"] for b in blocks if b["type"] == "text"),
        "tool_call": ToolCall(calls[0]["id"], calls[0]["name"], calls[0]["input"])
        if calls else None,
        "extra_tool_ids": tuple(b["id"] for b in calls[1:]), "stop_reason": stop,
        "usage": USAGE, "model": "claude-opus-5-6", "fallback": False, **more})


def call_block(name: str, **fields: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"toolu_{next(_numbers):04d}", "name": name, "input": fields}


def tool(name: str, *, spoken: str = "", **fields: Any) -> list[Any]:
    """The model calls a tool, sometimes after a few words."""
    blocks = [{"type": "text", "text": spoken}] if spoken else []
    return [*([SpeechDelta(spoken)] if spoken else []), ToolStarted(name),
            _reply([*blocks, call_block(name, **fields)], "tool_use")]


def answer(step_id: str, value: Any, heard: str, **more: Any) -> list[Any]:
    return tool("record_answer", step_id=step_id, answer=str(value), heard=heard, **more)


def correction(step_id: str, value: Any, heard: str, **more: Any) -> list[Any]:
    return tool("correct_answer", step_id=step_id, answer=str(value), heard=heard, **more)


def says(*parts: Any) -> list[Any]:
    """The model speaks. A `Gate` between two parts makes it wait there."""
    text = "".join(p for p in parts if isinstance(p, str))
    return [*(SpeechDelta(p) if isinstance(p, str) else p for p in parts),
            _reply([{"type": "text", "text": text}], "end_turn")]


def declined() -> list[Any]:
    """The safety filters stopped the request, on every model."""
    return [replace(_reply([], "refusal"), content=())]


class Gate:
    """A place where the model waits until the test opens it."""

    def __init__(self) -> None:
        self.opened = asyncio.Event()

    def open(self) -> None:
        self.opened.set()


_REQUEST_FIELDS = {"model", "max_tokens", "system", "tools", "tool_choice", "output_config",
                   "betas", "fallbacks", "cache_control", "messages"}


def _committed(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Up to the last reply of the model."""
    last = max((n for n, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
    return messages[:last + 1]


def request_problems(request: dict[str, Any], before: Sequence[dict[str, Any]] = ()) -> list[str]:
    """What the API would refuse, or what would lose the cache or the thinking of the model.
    `before`: the earlier requests of the same call."""
    out: list[str] = []
    if set(request) != _REQUEST_FIELDS:
        out.append(f"fields of the request: {sorted(set(request) ^ _REQUEST_FIELDS)}")
    text = json.dumps(request, ensure_ascii=False)
    out += [f"the request holds {name}" for name, secret in (
        ("the phone number", CALLER[1:]), ("the CallSid", CALL_SID), ("the SessionId", SESSION_SID),
        ("the AccountSid", ACCOUNT_SID), ("the token", AUTH_TOKEN)) if secret in text]

    messages = request["messages"]
    if not messages or messages[0]["role"] != "user":
        return [*out, "the first message is not from the user"]
    if messages[-1]["role"] == "assistant":
        out.append("the last message is from the assistant")
    waiting: list[str] = []                            # calls without a result yet
    for n, message in enumerate(messages):
        role, content = message["role"], message["content"]
        after = messages[n + 1]["role"] if n + 1 < len(messages) else None
        if role == "system":
            if messages[n - 1]["role"] != "user" or after not in (None, "assistant"):
                out.append(f"message {n}: a system message in the wrong place")
            if not isinstance(content, str) or not content.startswith(APP_NOTE_OPENING + "\n"):
                out.append(f"message {n}: a system message without its first line")
            continue
        if after == role:
            out.append(f"message {n}: two messages in a row from the {role}")
        if not content:
            out.append(f"message {n}: empty")
        if any(b["type"] == "text" and not b["text"].strip() for b in content):
            out.append(f"message {n}: an empty text")
        if role == "assistant":
            waiting = [b["id"] for b in content if b["type"] == "tool_use"]
            continue
        results = [b["tool_use_id"] for b in content if b["type"] == "tool_result"]
        if results != waiting or [b["type"] for b in content[:len(results)]] != [
                "tool_result"] * len(results):
            out.append(f"message {n}: results {results} for the calls {waiting}")
        waiting = []

    if before:
        fixed = _REQUEST_FIELDS - {"messages"}
        if any(request.get(name) != before[0].get(name) for name in fixed):
            out.append("a fixed part of the request has changed")
        kept, last = _committed(messages), before[-1]["messages"]
        if kept != _committed(last) and kept[:-1] != last:
            out.append("the history was rewritten")
    return out


class FakeLLM:
    """Plays a script, one item for each request:

    - a list of events, as `tool`, `says` and `declined` build them, with `Gate` or an exception
      anywhere in it;
    - an exception;
    - a function of the request that returns one of these.

    When the script is over, `model` answers. Without one, a request too many is a problem.
    """

    def __init__(self, *script: Any, model: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.script = deque(script)
        self.model = model
        self.requests: list[dict[str, Any]] = []
        self.prewarms: list[dict[str, Any]] = []
        self.problems: list[str] = []
        self.dropped = 0                               # requests closed before their end
        self.stuck = asyncio.Event()                   # waiting at a Gate
        self.prewarm_result: Any = Usage(input_tokens=2, cache_write_tokens=4000)

    async def prewarm(self, request: dict[str, Any]) -> Usage | None:
        self.prewarms.append(copy.deepcopy(request))
        if isinstance(self.prewarm_result, Exception):
            raise self.prewarm_result
        return self.prewarm_result

    @asynccontextmanager
    async def stream(self, request: dict[str, Any]) -> AsyncIterator[AsyncIterator[Any]]:
        request = copy.deepcopy(request)
        first_words = json.dumps(request["messages"][:1])
        same_call = [r for r in self.requests if json.dumps(r["messages"][:1]) == first_words]
        self.problems += request_problems(request, same_call)
        self.requests.append(request)
        events = self._play(self._next(request))
        try:
            yield events
        finally:
            await events.aclose()

    def _next(self, request: dict[str, Any]) -> Any:
        if self.script:
            step = self.script.popleft()
        elif self.model is not None:
            step = self.model
        else:
            self.problems.append("one request more than the script")
            return LLMError("api_error", "end of the script")
        return step(request) if callable(step) else step

    async def _play(self, step: Any) -> AsyncIterator[Any]:
        over = False
        try:
            for event in step if isinstance(step, list) else [step]:
                if isinstance(event, Gate):
                    self.stuck.set()
                    try:
                        await event.opened.wait()
                    finally:
                        self.stuck.clear()
                    continue
                over = isinstance(event, (Reply, Exception))
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            self.dropped += not over


def said_to_model(request: dict[str, Any]) -> str:
    """Everything after the last reply of the model: results, words and facts, one per line."""
    messages = request["messages"]
    lines: list[str] = []
    for message in messages[len(_committed(messages)):]:
        if message["role"] == "system":
            lines.append(message["content"])
            continue
        lines += [b["content"] if b["type"] == "tool_result" else b["text"]
                  for b in message["content"]]
    return "\n".join(lines)


class OfflineModel:
    """A few rules in the place of the model: enough for a free conversation without a key.

    It reads the same request as the model, so it knows only what the model would know.
    """

    _ASKED = re.compile(r"asked (?:again )?(\w+)")
    _CHANGED = re.compile(r"\b(sorry|actually|i mean|no wait|pardon|en fait|plutôt|non,)", re.I)

    def __init__(self, questionnaire: Questionnaire) -> None:
        self._q = questionnaire
        self._ids = [s.id for s in questionnaire.steps]

    def __call__(self, request: dict[str, Any]) -> Any:
        words = [b["text"] for b in next(m for m in reversed(request["messages"])
                                         if m["role"] == "user")["content"] if b["type"] == "text"]
        notes = self._notes(request["messages"])
        lang = self._language(notes)
        text = words[-1] if words else ""
        asked = [m for m in self._ASKED.findall(notes) if m in self._ids]
        current = asked[-1] if asked else None
        if "Would you" in notes or "want to change" in notes.rsplit("asked", 1)[-1]:
            current = None

        for other, names in (("fr", r"\b(french|français)\b"), ("en", r"\b(english|anglais)\b")):
            if other != lang and re.search(names, text, re.I):
                return tool("switch_language", language=other)
        if not asked:
            return self._before_consent(text, lang)
        if evidence.asks_why(text, lang):
            return tool("explain_question", step_id=current or asked[-1])
        if evidence.asks_to_repeat(text, lang):
            return tool("repeat_question", form="full")
        if self._CHANGED.search(text) or current is None:
            for step_id in self._earlier(asked, current, text, lang):
                if (value := self._read(step_id, text, lang)) is not None:
                    return correction(step_id, value, text)
        if current is not None:
            value = self._read(current, text, lang)
            if value is not None:
                return answer(current, value, text)
        return says("Sorry, I did not catch that." if lang == "en"
                    else "Pardon, je n'ai pas compris.")

    def _earlier(self, asked: list[str], current: str | None, text: str, lang: str) -> list[str]:
        """The questions that these words may correct, the most likely first: those that share a
        word with them ("five people"), then the latest. An open question takes any words, so it
        comes last."""
        def words(sentence: str) -> set[str]:
            return set(re.findall(r"\w{4,}", sentence.lower()))

        def rank(step_id: str) -> tuple[bool, int]:
            step = self._q.step(step_id)
            return step.type == "open_short", -len(words(text) & words(step.prompt(lang)))

        return sorted((s for s in reversed(list(dict.fromkeys(asked))) if s != current), key=rank)

    @staticmethod
    def _notes(messages: list[dict[str, Any]]) -> str:
        """What the app wrote: results and facts."""
        parts = []
        for message in messages:
            if message["role"] == "system":
                parts.append(message["content"])
            elif message["role"] == "user":
                parts += [b["content"] for b in message["content"] if b["type"] == "tool_result"]
        return "\n".join(parts)

    @staticmethod
    def _language(notes: str) -> str:
        found = re.findall(r"The call (?:is|goes on) in (English|French|en|fr)", notes)
        return "fr" if found and found[-1] in ("French", "fr") else "en"

    def _before_consent(self, text: str, lang: str) -> Any:
        if re.search(r"\b(robot|human|person|real|humain|personne)\b", text, re.I):
            return says("I am software, not a person." if lang == "en"
                        else "Je suis un logiciel, pas une personne.")
        if re.search(r"\b(sure|fine|happy to|go ahead|bien sûr|allez-y|volontiers)\b", text, re.I):
            return tool("record_consent", decision="yes", heard=text)
        return says("It is a short survey about the cost of food." if lang == "en"
                    else "C'est une courte enquête sur le coût de la nourriture.")

    def _read(self, step_id: str, text: str, lang: str) -> str | None:
        """The value of these words for a question, or None."""
        step = self._q.step(step_id)
        plain = evidence.plain_answer(step, text, lang)
        if plain is not None:
            return {"option": plain.option, "number": f"{plain.number or 0:g}",
                    "words": "words"}.get(plain.kind, plain.kind)
        if step.type == "numeric":
            values = evidence.spoken_numbers(text, lang).values
            return f"{min(values):g}" if len(values) == 1 else None
        if step.type == "open_short":
            return None if "?" in text else "words"
        if step.type == "yes_no" and re.match(r"\s*(yes|yeah|no|oui|non)\b", text, re.I):
            return "no" if re.match(r"\s*no", text, re.I) else "yes"
        return evidence.rules_opinion(step, text, lang)


# --------------------------------------------------------------------------
# A whole call
# --------------------------------------------------------------------------

class _LogBook(logging.Handler):
    """Keeps the log of a test instead of printing it."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Call:
    """One call, from the first word to the end:

        async with Call(answer("household_size", 4, "four"), ...) as call:
            await call.agree()
            await call.say("There are four of us.")
            self.assertEqual(call.answers(), {"household_size": 4})

    Leaving the block hangs up if the call is not over, then checks that nothing went wrong
    unseen: no unexpected error, no bad message, no bad request, no personal data anywhere.
    """

    patience_s = 10.0
    """Real seconds to wait for the app before saying that it is stuck."""

    def __init__(self, *script: Any, model: Callable[[dict[str, Any]], Any] | None = None,
                 llm: FakeLLM | None = None, language: str = "en", with_model: bool = True,
                 speed: float = 14.0, reports: bool = False, voice_events: bool = False,
                 expect_errors: bool = False, **settings: Any) -> None:
        self.settings = make_settings(**settings)
        self.llm = llm or FakeLLM(*script, model=model)
        self.clock = FakeClock()
        self.timers = FakeTimers(self.clock)
        self.q = food_pulse()
        self.log = _LogBook()
        self.book = LatencyBook()
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.usage: list[Usage] = []
        self.end: SessionEnd | None = None
        self._language, self._with_model = language, with_model
        self._voice = {"speed": speed, "reports": reports, "voice_events": voice_events}
        self._expect_errors = expect_errors
        self._mark = 0

    async def __aenter__(self) -> Call:
        logger = logging.getLogger("ndara")
        self._logger_state = (logger.propagate, logger.level)
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        logger.addHandler(self.log)
        self.store = Store(":memory:")
        call = CallInfo("c_test2345", CALL_SID, SESSION_SID, "r_testcaller", self._language,
                        demo=True)
        publish = EventBus().for_call(call.call_ref)

        def emit(kind: str, data: dict[str, Any]) -> None:
            self.published.append((kind, json.loads(json.dumps(data))))
            publish(kind, data)

        self.engine = InterviewEngine(self.store, self.q, coder=RulesCoder(), offer_corpus=False)
        self.desk = InterviewDesk(self.engine, call, emit=emit,
                                  public_words=self.settings.public_words)
        self.tools = ToolRunner(self.desk, self.q, self.settings)
        self.agent = (InterviewAgent(self.llm, self.q, self.settings, tools=TOOLS)
                      if self._with_model else None)
        self.socket = FakeSocket()
        self.caller = FakeCaller(self.socket, self.clock, **self._voice)
        self.caller.language = self.settings.locales[self._language].code
        self.session = CallSession(
            call, self.socket, desk=self.desk, agent=self.agent, tools=self.tools,
            questionnaire=self.q, emit=emit, latency=self.book, settings=self.settings,
            clock=self.clock, timers=self.timers, on_usage=self.usage.append)
        self._run = asyncio.create_task(self.session.run())
        while "playback" not in self.timers.due and not self._run.done():
            await asyncio.sleep(0.001)                 # the interview is opened in a thread
        await self.idle()
        return self

    async def __aexit__(self, kind: Any, error: Any, trace: Any) -> None:
        try:
            if kind is None:
                self.caller.hang_up()
                await self.wait(20)                    # after a lost connection, the app waits
                self.end = await asyncio.wait_for(self._run, 10)
                left_open = self.interview.disposition == "in_progress"
        finally:
            self._run.cancel()
            await asyncio.gather(self._run, return_exceptions=True)
            logger = logging.getLogger("ndara")
            logger.removeHandler(self.log)
            logger.propagate, level = self._logger_state
            logger.setLevel(level)
            rows = json.dumps([self.store.conn.execute(f"SELECT * FROM {table}").fetchall()
                               for table in ("events", "interviews", "turns")], default=tuple)
            self.store.close()
        if kind is None:
            problems = [*self.caller.problems, *self.llm.problems, *self._leaks(rows)]
            if not self._expect_errors:
                problems += [line for line in self.log.lines if "unexpected" in line]
                problems += ["the interview is still open"] * left_open
                problems += ["a reply of the script was not used"] * len(self.llm.script)
                problems += self._page()
            if problems:
                raise AssertionError("\n".join(problems))

    def _leaks(self, rows: str) -> list[str]:
        """Section 1: no phone number and no Twilio id outside the process."""
        places = {"the events": json.dumps(self.published), "the log": "\n".join(self.log.lines),
                  "the database": rows}
        return [f"{place}: holds {secret[:4]}..." for place, text in places.items()
                for secret in (CALLER[1:], CALL_SID, SESSION_SID, ACCOUNT_SID, AUTH_TOKEN)
                if secret in text]

    def _page(self) -> list[str]:
        """The live page shows every word that was said, in order, and nothing else. What it hides
        can be anything. A text sent into a dead connection is shown all the same."""
        said = " ".join(" ".join(c.text for c in self.caller.cycles).split())
        shown = [data["text"] for data in self.events("agent.said")]
        pattern = r"\s*".join(".*?" if text is None else re.sub(
            r"\\\[(TEL|EMAIL|NOM)\\\]", ".*?", re.escape(" ".join(text.split())))
            for text in shown)
        lost = (self.caller.reconnected or self.socket.too_late
                or self.socket._gone not in (None, 1000))
        if lost or re.fullmatch(pattern, said):
            return []
        return [f"the page shows {shown}\n    but this was said: {said!r}"]

    # -- time --

    async def _first(self, *work: Any) -> set[asyncio.Future[Any]]:
        """Wait for one of these, or for the end of the call."""
        tasks = {asyncio.ensure_future(w) for w in work}
        done, _ = await asyncio.wait({*tasks, self._run}, timeout=self.patience_s,
                                     return_when=asyncio.FIRST_COMPLETED)
        for task in tasks - done:
            task.cancel()
        await asyncio.gather(*(tasks - done), return_exceptions=True)
        if not done:
            raise AssertionError("the call is stuck")
        return done

    async def idle(self) -> None:
        """Wait until the app has nothing left to do: everything is read and the model is silent,
        or stops at a Gate."""
        while not self._run.done():
            await self._first(self.socket.read())
            settled = asyncio.ensure_future(self.session.settled())
            done = await self._first(settled, self.llm.stuck.wait())
            if settled in done or self._run in done:
                break
            await self._first(self.session._mailbox.join())
            if self.llm.stuck.is_set():
                break
        if self._run.done():
            self.end = self._run.result()

    async def wait(self, seconds: float) -> None:
        """Let time pass. The timers ring in order."""
        until = self.clock.now + seconds
        await self.idle()
        while not self._run.done():
            due, played = self.timers.next(), self.caller.next_report()
            at = min((t for t in (due and due[0], played) if t is not None), default=None)
            if at is None or at > until:
                break
            self.clock.now = max(self.clock.now, at)
            if played == at:
                self.caller.report()
            else:
                self.timers.fire(due[1])
            await self.idle()
        self.clock.now = max(self.clock.now, until)

    async def listen(self) -> str:
        """Hear the app out, and a short moment more. Returns what it said."""
        while (ends_at := self.caller.ends_at()) is not None and not self._run.done():
            await self.wait(ends_at - self.clock.now)
        await self.wait(0.4)
        return self.last

    # -- the caller --

    def _acts(self) -> None:
        self._mark = len(self.caller.cycles)

    async def say(self, words: str) -> str:
        """A normal turn: hear the app out, then speak. Returns what the app says next."""
        await self.listen()
        return await self.say_now(words)

    async def say_now(self, words: str) -> str:
        self._acts()
        self.caller.say(words)
        await self.idle()
        return self.last

    async def cut_in(self, words: str, *, after: float = 1.0) -> str:
        """Speak over the app, `after` seconds from now. The voice stops at the first sound; the
        words come when the sentence is over."""
        await self.wait(after)
        self._acts()
        self.caller.begin()
        await self.wait(0.9)
        self.caller.say(words)
        await self.idle()
        return self.last

    async def cough(self, *, after: float = 1.0) -> str:
        await self.wait(after)
        self._acts()
        self.caller.begin()
        await self.idle()
        return self.last

    async def press(self, keys: str) -> str:
        """Type on the keypad, at once. Returns what the app says next."""
        self._acts()
        for n, key in enumerate(keys):
            if n:
                await self.wait(0.3)
            self.caller.press(key)
            await self.idle()
        return self.last

    async def agree(self) -> str:
        """Hear the whole opening, and say yes."""
        return await self.say("Yes.")

    async def reconnect(self) -> None:
        """Twilio opens a new socket for the call."""
        self.socket = FakeSocket()
        self.caller.connect(self.socket)
        self._acts()
        self.session.attach(self.socket)
        await self.idle()

    async def finish(self) -> SessionEnd:
        """Let the call end by itself, after the goodbye."""
        await self.wait(60)
        if self.end is None:
            raise AssertionError("the call is not over")
        return self.end

    # -- what happened --

    @property
    def last(self) -> str:
        """What the app has said since the caller last did something."""
        return " ".join(c.text.strip() for c in self.caller.cycles[self._mark:])

    def events(self, kind: str) -> list[dict[str, Any]]:
        return [data for name, data in self.published if name == kind]

    @property
    def interview(self) -> Any:
        return self.store.get_interview(self.desk.interview_id or "")

    def turns(self) -> dict[str, Any]:
        """The turn that counts for each step."""
        return self.engine.answers(self.desk.interview_id or "")

    def answers(self) -> dict[str, Any]:
        """Step -> code, number, or the caller's words."""
        return {step_id: turn.value_num if turn.code == "__num__"
                else turn.raw_text if turn.code == "__verbatim__" else turn.code
                for step_id, turn in self.turns().items()}


FULL_CALL: tuple[tuple[str, list[Any]], ...] = (
    ("There are four of us.", answer("household_size", 4, "four of us")),
    ("At the supermarket.", answer("main_shop", "supermarket", "at the supermarket")),
    ("About a hundred and twenty bucks.",
     answer("food_spend_week", 120, "a hundred and twenty bucks")),
    ("A bit more.", answer("price_change", "more", "a bit more")),
    ("Yes, we did.", answer("ate_less", "yes", "yes, we did")),
    ("Meat.", answer("cut_first", "meat_fish", "meat")),
    ("Every day.", answer("veg_days", 7, "every day")),
    ("Beef, it has doubled.", answer("hardest_food", "words", "beef, it has doubled")),
)
"""A caller who answers everything, and what the model makes of each sentence."""

FULL_ANSWERS = {"household_size": 4, "main_shop": "supermarket", "food_spend_week": 120,
                "price_change": "more", "ate_less": "yes", "cut_first": "meat_fish",
                "veg_days": 7, "hardest_food": "Beef, it has doubled."}


def script_of(turns: Iterable[tuple[str, list[Any]]]) -> list[Any]:
    return [reply for _, reply in turns]
