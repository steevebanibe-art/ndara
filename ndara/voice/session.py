"""One phone call (design, sections 12 to 16).

Everything that happens goes through one mailbox: what Twilio sends, what the model answers, the
timers, and what the server asks. One loop reads it, and only this loop changes the phase, the
floor, the history or the record of what was said. So there is nothing to lock, and a model reply
that comes too late is simply never read.
"""
from __future__ import annotations

import asyncio
import logging
import re
import traceback
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace
from itertools import groupby
from pathlib import Path
from typing import Any, Union

from ..corpus import redact_text
from ..models import utcnow
from ..questionnaire import Questionnaire
from .agent import InterviewAgent
from .config import WARNING_BEFORE_END_S, VoiceSettings
from .evidence import (
    asks_to_repeat,
    asks_why,
    is_backchannel,
    is_erase_request,
    is_here,
    is_hesitation,
    is_nothing_to_change,
    is_plain_yes,
    is_small_talk,
    is_stop_request,
    language_request,
    plain_answer,
    plain_consent,
)
from .interview import InterviewDesk
from .keypad import KeyAction, KeypadBuffer
from .latency import LatencyBook, TurnClock
from .protocol import (
    CallerWords,
    Inbound,
    Interrupted,
    KeyPress,
    ProtocolError,
    RelayError,
    RelayInfo,
    config_message,
    end_message,
    language_message,
    parse_inbound,
)
from .script import HEARD_ENOUGH, after, closing, notice, out_of_range, phrase, question_item
from .speech import SPEECH_MARGIN_S, HeardReport, Speaker, SpeechLedger
from .tools import ToolRunner, answer_note
from .twiml import option_hints
from .types import (
    AgentEvent,
    AnswerPath,
    CallInfo,
    Clock,
    CloseReason,
    DeskReply,
    Emit,
    Floor,
    Heard,
    Lang,
    OpenQuestion,
    Phase,
    Proposal,
    RelayClosed,
    RelaySocket,
    Reply,
    ReplyFailed,
    SpeechDelta,
    SpokenItem,
    TimerFired,
    Timers,
    ToConfirm,
    ToolCall,
    ToolOutcome,
    Usage,
    Utterance,
)

logger = logging.getLogger("ndara.voice.session")

WRAP_UP_SILENCE_S = 5.0
HOLD_S = 2.5                             # for the end of a sentence that has begun
AFTER_CUT_S = 2.5                        # for words after a cut; without any, it was a cough
GRACE_S = 15.0                           # for Twilio to reconnect
RESUME_S = 1.0                           # for what the caller did while the socket was down
HANG_UP_S = 5.0                          # for Twilio to close the socket after `end`
HARD_STOP_S = 60.0                       # after the time limit, for a call that is still open

EARLY_YES_S = 1.0
"""A yes counts when at most this much of the consent text is left: the end of the question."""
REACTION_S = 1.0
"""Words that arrive sooner than this after a sentence was sent do not answer it."""
PAUSE_S = 3.0
"""A voice that stops earlier than this before the estimated end may only pause between two
sentences."""
VOICE_OFF_S = 0.6
"""A voice that stays off for this long near the end of the text has finished: it is faster than
our estimate."""
NEAR_THE_END = 0.3
"""Share of a speech that may be left, by our estimate, when it is in fact over."""
SLOWEST_VOICE = 1.35
"""Extra time for the goodbye, because `end` cuts whatever is still being said."""
FASTEST_VOICE = 0.5
"""No voice needs less than this share of the estimated time."""

MAX_WORDS_CHARS = 1000
MAX_REPLY_CHARS = 420
MODEL_CALLS_PER_TURN = 2
FAILED_TURNS_BEFORE_REST = 2
TURNS_OF_REST = 3
"""Caller turns without the model, after it failed twice. Then it is asked again."""
TURNS_BEFORE_KEYPAD = 4
FAILURES_BEFORE_KEYPAD = 2
CONSENT_FAILURES = 3
SILENCES = 3
UNREADABLE_FRAMES = 10
MEASURED_CHARS = 200
"""Less text than this does not tell how fast the voice reads."""
OPENING_KEYS = ("1", "2", "9")
"""The keys that mean something before the agreement. No other one is shown."""
RECONNECT_CODES = {1001, 1006, 1011, 1012, 1013}
"""Twilio opens a new socket after these codes. Any other code is the end of the call."""
DROPPED_REQUEST = Usage(input_tokens=150, output_tokens=150, cache_read_tokens=6000,
                        cache_write_tokens=300)
"""Estimated, for the daily budget. The API bills what a cancelled request has read and written, but
the count only comes with the end of a reply."""

_LANGUAGE_NAMES = {"en": "English", "fr": "French"}
_SENTENCE_END = re.compile(r"[.!?…](?=\s|$)")


@dataclass(frozen=True)
class AgentSignal:
    """Something from the model. `turn`: number of the request it answers."""

    turn: int
    event: AgentEvent


@dataclass(frozen=True)
class SessionEnd:
    reason: CloseReason
    disposition: str
    duration_s: float
    usage: Usage


SessionEvent = Union[Inbound, AgentSignal, TimerFired, RelayClosed]


@dataclass(frozen=True)
class _Lost:
    socket: RelaySocket
    code: int


@dataclass(frozen=True)
class _Attached:
    socket: RelaySocket


@dataclass(frozen=True)
class _Stop:
    reason: CloseReason


@dataclass
class _Turn:
    """One caller turn: from their last word or key to what the app says back."""

    clock: TurnClock
    step_id: str | None
    path: AnswerPath
    rounds: int = 0
    tool: str | None = None
    filler: bool = False
    reply: Reply | None = None
    reported: bool = False

    def keep(self, reply: Reply) -> None:
        """The tokens of every model call of the turn count, not only of the last one."""
        before = self.reply
        self.reply = reply if before is None else replace(
            reply, usage=before.usage + reply.usage, fallback=before.fallback or reply.fallback)


# --------------------------------------------------------------------------
# Timers
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class _Ring(TimerFired):
    serial: int = 0


class LoopTimers:
    """Timers of the event loop. A timer that rang just before it was cancelled is `stale`."""

    def __init__(self, fire: Callable[[TimerFired], None]) -> None:
        self._fire = fire
        self._count = 0
        self._current: dict[str, tuple[int, asyncio.TimerHandle]] = {}

    def start(self, name: str, seconds: float) -> None:
        self.cancel(name)
        self._count += 1
        handle = asyncio.get_running_loop().call_later(
            max(0.0, seconds), self._fire, _Ring(name, self._count))
        self._current[name] = (self._count, handle)

    def cancel(self, name: str) -> None:
        known = self._current.pop(name, None)
        if known is not None:
            known[1].cancel()

    def stale(self, event: TimerFired) -> bool:
        known = self._current.get(event.name)
        return isinstance(event, _Ring) and (known is None or known[0] != event.serial)


def _where(error: BaseException) -> str:
    """An unexpected error, for the log: its type and its place. Its text may hold what the
    caller said, so it is left out."""
    frames = traceback.extract_tb(error.__traceback__)
    place = f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""
    return f"{type(error).__name__}{place}"


def _is_on(value: Any) -> bool | None:
    """Twilio does not document the values of its speaker events: read them liberally."""
    text = str(value).strip().lower()
    if text in ("on", "true", "1", "start", "started"):
        return True
    return False if text in ("off", "false", "0", "stop", "stopped") else None


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------

class CallSession:
    """The conversation of one call. `run` is its whole life. `start` and `handle` are its steps,
    for tests."""

    call: CallInfo
    phase: Phase
    floor: Floor

    def __init__(self, call: CallInfo, socket: RelaySocket, *, desk: InterviewDesk,
                 agent: InterviewAgent | None, tools: ToolRunner, questionnaire: Questionnaire,
                 emit: Emit, latency: LatencyBook, settings: VoiceSettings, clock: Clock,
                 timers: Callable[[Callable[[TimerFired], None]], Timers] | None = None,
                 on_usage: Callable[[Usage], None] | None = None) -> None:
        self.call = call
        self.phase = "opening"
        self.floor = "listening"
        self._socket: RelaySocket | None = socket
        self._desk, self._agent, self._tools = desk, agent, tools
        self._q, self._settings = questionnaire, settings
        self._emit, self._book, self._clock = emit, latency, clock
        self._on_usage = on_usage

        self._mailbox: asyncio.Queue[tuple[float, Any]] = asyncio.Queue()
        self._timers: Timers = (timers or LoopTimers)(self._post)
        self._armed: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._running = False
        self._over = asyncio.Event()
        self._ended: SessionEnd | None = None
        self._broken = False
        self._reason: CloseReason = "completed"        # known once the phase is `closing`
        self._began = clock()
        self._usage = Usage()

        # Speech
        self._ledger = SpeechLedger(clock, paces=settings.paces)
        self._speaker = Speaker(self._send, self._ledger, locales=settings.locales,
                                language=call.language)
        self._keypad = KeypadBuffer()
        self._key_at = float("-inf")
        self._cut_in = False                           # Twilio reported a cut, no words yet
        self._last_cut: HeardReport | None = None      # how the last speech was cut, if it was
        self._voice_reported = False                   # Twilio says when the voice starts
        self._voice_on_at: float | None = None         # when it did, for the speech in progress
        self._voice_off_at: float | None = None        # off since then, near the end of it
        self._reading: tuple[Lang, int] | None = None  # a speech that can tell its pace
        self._pace: dict[Lang, tuple[int, float]] = {}  # characters and seconds measured so far
        self._ignoring_okay: bool | None = False       # setting in force at Twilio
        self._unsaid = False                           # nothing was asked since a reconnection

        # Opening and consent
        self._opening = False                          # the announcement is being played
        self._early_yes: tuple[float, Utterance | None] | None = None   # when, and the words
        self._kept: list[Utterance] = []
        self._agreed = False
        self._consent_failures = 0

        # Open question
        self._question: OpenQuestion | None = None
        self._window = Heard(None)
        self._asked: set[str] = set()
        self._turns_here = 0                           # caller turns without progress on it
        self._failures_here = 0                        # unclear turns on it
        self._probing = False                          # the last speech was another question
        self._to_confirm: ToConfirm | None = None      # the value it asked to confirm, if any
        self._asked_if_there = False                   # it began with "Are you still there?"
        self._silences = 0
        self._time_is_short = False                    # and the caller was not told yet
        self._late = False

        # Model
        self._request = 0                              # number of the one in progress, or 0
        self._requests = 0
        self._task: asyncio.Task[None] | None = None
        self._facts: list[str] = []
        self._facts_sent = 0
        self._talking = False                          # the caller talks while the model thinks
        self._finished_reply: Reply | ReplyFailed | None = None
        self._reply_size = 0
        self._clipped = False
        self._failed_turns = 0
        self._mode = "llm" if agent is not None else "rules"
        self._resting: InterviewAgent | None = None    # the model, after too many failures
        self._back_at = 0                              # number of the turn that asks it again
        self._turn: _Turn | None = None
        self._turns = 0
        self._plan_review()

    # ---------- life of the call ----------

    async def run(self) -> SessionEnd:
        """The whole call: opening speech, loop, end."""
        self._running = True
        try:
            await self._safely(self.start())
            while self._ended is None:
                at, event = await self._mailbox.get()
                try:
                    await self._step(event, at)
                finally:
                    self._mailbox.task_done()
        finally:
            await self._clean_up()
        assert self._ended is not None
        return self._ended

    async def start(self) -> None:
        """Open the interview and speak the announcement. `run` begins with it."""
        if self._running and self._socket is not None:
            self._spawn(self._read(self._socket))
        await self._desk.start()
        self._emit("call.started", {"language": self.call.language, "demo": self.call.demo})
        self._set_phase("consent")
        self._note(f"The call is in {_LANGUAGE_NAMES[self._lang]}.")
        self._arm("warning", self._settings.max_call_s - WARNING_BEFORE_END_S)
        self._arm("deadline", self._settings.max_call_s)
        self._arm("hard_stop", self._settings.max_call_s + HARD_STOP_S)
        await self._say(self._desk.opening())

    async def handle(self, event: SessionEvent) -> None:
        """One step of the loop, as if this event had just arrived."""
        await self._step(event, self._clock())

    async def settled(self) -> None:
        """Wait until everything that has arrived is handled and the model is silent. Without
        `run`, do the work of its loop. For tests and simulations."""
        while self._ended is None:
            while not self._running and not self._mailbox.empty():
                at, event = self._mailbox.get_nowait()
                await self._step(event, at)
                self._mailbox.task_done()
            await self._mailbox.join()
            if self._task is None or self._task.done():
                if self._mailbox.empty():
                    return
            else:
                await asyncio.wait({self._task})

    def attach(self, socket: RelaySocket) -> None:
        """Twilio has opened a new socket for this call."""
        self._post(_Attached(socket))

    async def stop(self, reason: CloseReason) -> None:
        """Called by the server: the caller hung up, the connection failed, or the server stops.
        Returns when the call is over."""
        if self._running:
            self._post(_Stop(reason))
            await self._over.wait()
        else:
            await self.handle(_Stop(reason))  # type: ignore[arg-type]

    # ---------- the loop ----------

    def _post(self, event: Any) -> None:
        self._mailbox.put_nowait((self._clock(), event))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _read(self, socket: RelaySocket) -> None:
        """Move what Twilio sends into the mailbox."""
        unreadable = 0
        while True:
            try:
                raw = await socket.receive()
            except RelayClosed as closed:
                self._post(_Lost(socket, closed.code))
                return
            try:
                event = parse_inbound(raw)
            except ProtocolError as error:
                unreadable += 1
                logger.warning("call %s: unreadable frame, %s", self.call.call_ref, error)
                if unreadable == UNREADABLE_FRAMES:
                    self._post(_Stop("error"))
                    return
                continue
            unreadable = 0
            self._post(event)

    async def _step(self, event: Any, at: float) -> None:
        if self._ended is None:
            await self._safely(self._react(event, at))

    async def _safely(self, step: Coroutine[Any, Any, None]) -> None:
        """A bug or a full disk must not leave the interview open nor the caller in silence."""
        try:
            await step
        except Exception as error:  # noqa: BLE001
            logger.error("call %s: unexpected %s", self.call.call_ref, _where(error))
            await self._give_up()

    async def _react(self, event: Any, at: float) -> None:
        match event:
            case AgentSignal():
                if event.turn == self._request:
                    await self._from_model(event.event)
            case CallerWords(final=False):
                self._caller_talks()
            case CallerWords():
                await self._words(event.text, at)
            case KeyPress():
                await self._key(event.digit, at)
            case Interrupted():
                await self._interrupted(event)
            case TimerFired():
                await self._timer(event)
            case RelayInfo():
                await self._info(event)
            case RelayError():
                logger.warning("call %s: Twilio reports error %s", self.call.call_ref,
                               event.code or "without a code")
            case _Attached():
                await self._socket_back(event.socket)
            case _Lost():
                if event.socket is self._socket:
                    await self._socket_lost(event.code)
            case RelayClosed():
                await self._socket_lost(event.code)
            case _Stop():
                await self._stopped(event.reason)

    def _arm(self, name: str, seconds: float) -> None:
        self._armed.add(name)
        self._timers.start(name, seconds)

    def _disarm(self, *names: str) -> None:
        for name in names:
            if name in self._armed:
                self._armed.discard(name)
                self._timers.cancel(name)

    async def _timer(self, event: TimerFired) -> None:
        stale = getattr(self._timers, "stale", None)
        if event.name not in self._armed or (stale is not None and stale(event)):
            return
        self._armed.discard(event.name)
        await {
            "playback": self._playback_over,
            "silence": self._silence,
            "hold": self._hold_over,
            "after_cut": self._nothing_after_cut,
            "digits": self._digits_paused,
            "filler": self._say_filler,
            "warning": self._time_almost_over,
            "deadline": self._out_of_time,
            "grace": self._waited_enough,
            "resume": self._resume,
            "voice_off": self._voice_stopped,
            "hard_stop": self._hard_stop,
        }[event.name]()

    # ---------- small helpers ----------

    @property
    def _lang(self) -> Lang:
        return self._desk.language

    def _set_phase(self, phase: Phase) -> None:
        if phase != self.phase:
            self.phase = phase
            self._emit("call.phase", {"phase": phase})

    def _note(self, fact: str) -> None:
        """Something the model must know next time. Never words of the caller, nor of the model,
        which may repeat them: these notes speak with the authority of the app (section 11.3)."""
        self._facts.append(fact)

    def _facts_told(self) -> None:
        """The facts of the last request are in the history now."""
        del self._facts[:self._facts_sent]
        self._facts_sent = 0

    def _plan_review(self) -> None:
        """The final review takes time, and only the model can take a correction."""
        self._tools.wrap_up = self._settings.wrap_up and not self._late and self._mode == "llm"

    def _heard(self) -> Heard:
        """What the caller said about the open question, with how much of it they had heard."""
        if self._question is None:
            return replace(self._window, question_fraction=1.0)
        return replace(self._window, question_fraction=self._ledger.question_fraction(
            self._question.step_id))

    def _empty_window(self) -> Heard:
        """The caller has said nothing yet about the open question."""
        step_id = self._question.step_id if self._question else None
        if step_id is not None and step_id == self._window.step_id:
            return replace(self._window, utterances=())
        return Heard(step_id, asked_at=utcnow(), asked_clock=self._clock())

    def _new_turn(self, at: float, path: AnswerPath) -> None:
        self._report_latency(final=True)
        self._turns += 1
        clock = TurnClock(self._turns, self._clock)
        clock.mark("input", at)
        self._turn = _Turn(clock, self._question.step_id if self._question else None, path)

    def _report_latency(self, *, final: bool = False) -> None:
        """Publish the figures of the turn, once. If Twilio says when the voice starts, wait for
        it, but not after the turn is over."""
        turn = self._turn
        if turn is None or turn.reported or not turn.clock.marked("first_speech"):
            return
        if self._voice_reported and not final and not turn.clock.marked("agent_speaking"):
            return
        turn.reported = True
        figures = turn.clock.result(path=turn.path, step_id=turn.step_id, rounds=turn.rounds,
                                    tool=turn.tool, filler=turn.filler, reply=turn.reply)
        if figures is not None:
            self._book.add(figures)
            self._emit("turn.latency", asdict(figures))

    # ---------- to Twilio ----------

    async def _send(self, message: dict[str, Any]) -> None:
        if self._socket is None:
            return
        try:
            await self._socket.send(message)
        except RelayClosed:
            pass                                       # the reader has seen it too

    async def _ignore_okay(self, ignore: bool) -> None:
        """Twilio can drop "yeah" and "okay" while the app speaks: right for most questions,
        wrong when a yes is the answer (section 12.5)."""
        if self._ignoring_okay is not ignore:
            self._ignoring_okay = ignore
            await self._send(config_message({"ignoreBackchannel": ignore}))

    async def _say(self, items: Sequence[SpokenItem], *, lead: bool = False,
                   asks: bool = False) -> None:
        """Speak, right after the words of the model when it has just said some.

        `lead`: more will follow, so the floor is kept and the next text must not replace this
        one. `asks`: this speech asks something else than the open question.
        """
        if not lead:
            items = self._with_time_warning(items)
            question = self._question if any(i.kind == "question" for i in items) else None
            await self._ignore_okay(question is not None and question.type != "yes_no")
            self._probing, self._to_confirm, self._unsaid = asks, None, False
            self._asked_if_there = any(
                i.text == phrase("still_there", self._lang) for i in items)
        self._last_cut = None
        self._disarm("voice_off")
        self._voice_on_at = self._voice_off_at = None
        languages = {i.language or self._lang for i in items}
        self._reading = None
        if not (lead or self._speaker.streaming or self._ledger.playing()) and len(languages) == 1:
            self._reading = languages.pop(), sum(len(i.text) + 1 for i in items)
        # Only the last talk cycle can be replaced: the goodbye must not cut off the "Thank you"
        # that comes before it.
        cycles = [list(group) for _, group in groupby(
            items, key=lambda i: (i.language or self._lang, i.interruptible))]
        items = [replace(i, preemptible=cycle is cycles[-1] and not lead) if i.interruptible else i
                 for cycle in cycles for i in cycle]
        if any(i.kind == "announcement" for i in items):
            self._opening, self._early_yes, self._kept = True, None, []

        streamed = self._speaker.streaming
        if streamed:
            await self._speaker.finish(items)
            self._publish(SpokenItem("reply", self._speaker.spoken))
        else:
            await self._speaker.say(items)
        for item in items:
            self._publish(item)
        if self._turn is not None and any(i.kind != "filler" for i in items):
            self._turn.clock.mark("first_speech")
        if lead:
            return
        self.floor = "speaking"
        self._report_latency()
        left = max(0.0, (self._ledger.ends_at() or 0.0) - self._clock())
        if self.phase == "closing":
            left *= SLOWEST_VOICE
        self._arm("playback", left + SPEECH_MARGIN_S)

    def _with_time_warning(self, items: Sequence[SpokenItem]) -> Sequence[SpokenItem]:
        place = next((n for n, i in enumerate(items) if i.kind == "question"), None)
        if not self._time_is_short or place is None:
            return items
        self._time_is_short = False
        return [*items[:place], notice("time_almost_over", self._lang), *items[place:]]

    def _publish(self, item: SpokenItem) -> None:
        """Tell the live page what is being said."""
        if not item.text.strip():
            return
        if item.kind == "question" and self._question is not None:
            question = self._question
            self._emit("question.asked", {
                "step_id": question.step_id, "kind": question.type, "text": question.text,
                "position": question.position, "total": question.total,
                "again": question.step_id in self._asked})
            self._asked.add(question.step_id)
        elif item.kind == "why":
            self._emit("question.explained", {"step_id": item.step_id})
        # The model may repeat what the caller said.
        text = item.text.strip()
        if item.kind in ("reply", "ack"):
            text = redact_text(text, spoken_answer=True) if self._words_are_public() else None
        self._emit("agent.said", {"kind": item.kind, "text": text, "step_id": item.step_id,
                                  "language": item.language or self._lang})

    def _words_are_public(self) -> bool:
        return self._agreed and self._settings.public_words

    # ---------- the caller speaks ----------

    def _caller_talks(self) -> None:
        """Partial words. They are never used as an answer: they only say that more is coming."""
        if self.phase == "closing" or self.floor == "speaking":
            return                                     # `interrupt` will follow, if it can be cut
        self._disarm("silence", "after_cut", "resume")
        if self.floor == "thinking":
            self._talking = True
            self._speaker.hold()
        self._arm("hold", HOLD_S)

    async def _hold_over(self) -> None:
        """The caller had begun to talk again, and no sentence came out of it."""
        self._talking = False
        cut_in, self._cut_in = self._cut_in, False
        self._disarm("hold")
        if self.floor == "listening" and (self._opening or self._unsaid):
            await self._resume()                       # it came from before the reconnection
        elif self.floor == "listening" and cut_in:
            await self._nothing_after_cut()
        elif self.floor == "listening":
            self._wait_for_caller()
        elif self.floor == "thinking":
            await self._speaker.release()
            self._voice_started()
            reply, self._finished_reply = self._finished_reply, None
            if reply is not None:
                await self._reply_finished(reply)
            elif self.floor == "thinking":
                self._arm_filler()

    async def _words(self, text: str, at: float) -> None:
        """A complete sentence of the caller."""
        text = text.strip()[:MAX_WORDS_CHARS]
        if not text:
            if self.phase != "closing":
                await self._hold_over()
            return
        cut_in, self._cut_in = self._cut_in, False
        self._disarm("silence", "after_cut", "resume", "digits")
        self._keypad.clear()
        self._silences = 0
        said = Utterance(text, self._lang, at, over_speech=cut_in or self._opening)
        self._emit("caller.said", {
            "text": redact_text(text, spoken_answer=True) if self._words_are_public() else None,
            "over_speech": said.over_speech})

        if self.phase == "closing":
            # Once: another goodbye for each time they ask would never end.
            if self._reason != "erased" and is_erase_request(text, self._lang):
                await self._apply(await self._tools.erase())
            return
        if self._opening and await self._words_over_opening(said):
            if self._opening and self.floor == "listening":
                self._wait_for_caller()
            return
        if (self._asked_if_there and not self._request and is_here(text, self._lang)
                and not self._much_is_left()):
            await self._they_are_there(at)
            return
        thinking = is_hesitation(text, self._lang)
        if thinking or self._is_only_listening(text, cut_in):
            await self._go_on(cut_in, more_to_come=thinking)
            return

        self._talking = False
        self._disarm("hold")
        if self._request:
            await self._drop_request()
        elif self.floor == "speaking":
            self._disarm("playback")
            began = self._ledger.began_at()
            if began is None or at - began >= REACTION_S:
                # The caller could have cut this speech, and did not: it was over.
                self._ledger.finished()
        self._window = replace(self._window, utterances=(*self._window.utterances, said))
        await self._answer_to((said,), at)

    def _much_is_left(self) -> bool:
        """Whether the app is in the middle of what it is saying, even for a fast voice."""
        began, ends = self._ledger.began_at(), self._ledger.ends_at()
        if self.floor != "speaking" or began is None or ends is None:
            return False
        return ends - self._clock() > max(REACTION_S, NEAR_THE_END * (ends - began))

    def _is_only_listening(self, text: str, cut_in: bool) -> bool:
        """ "Okay", "mm-hmm" over a question that is not answered by yes or no. Once the question
        is over, the same words are for us: they get a reply."""
        if (self.phase != "interview" or self._probing or self._question is None
                or self._question.type == "yes_no" or not is_backchannel(text, self._lang)):
            return False
        if self._request or self._much_is_left():
            return True
        cut = self._last_cut
        return cut_in and cut is not None and not (
            cut.kind == "question" and cut.question_fraction >= HEARD_ENOUGH)

    async def _go_on(self, cut_in: bool, *, more_to_come: bool) -> None:
        """Words that need no reply. `more_to_come`: "let me see"."""
        if self.floor == "speaking":
            return
        if self.floor == "listening" and cut_in and more_to_come:
            self._cut_in = True                        # their answer still cuts the question
            self._disarm("hold")
            self._arm("after_cut", AFTER_CUT_S)
        elif self.floor == "listening" and cut_in:
            self._disarm("hold")
            await self._nothing_after_cut()            # it had stopped the question
        else:
            await self._hold_over()

    async def _they_are_there(self, at: float) -> None:
        """ "Yes" to "Are you still there?": the question again, at once."""
        self._talking = False
        self._disarm("hold", "playback")
        self._ledger.finished()
        self._new_turn(at, "rules")
        self._note("The caller said that they are still there. The app asked again what was open.")
        await self._say((notice("glad", self._lang), *self._open_items()))

    async def _answer_to(self, said: Sequence[Utterance], at: float) -> None:
        """A caller turn: rules first, for what must never wait or fail, then the model."""
        self._new_turn(at, "rules")
        if self.phase == "interview":
            self._turns_here += 1
        outcome = await self._by_simple_rules(said[-1].text)
        if outcome is None and not self._model_ready():
            outcome = await self._without_model("not_understood")
        if outcome is not None:
            await self._apply(outcome, note=True)
            return
        assert self._agent is not None and self._turn is not None
        self._turn.path = "llm"
        for utterance in said:
            self._agent.history.add_words(utterance.text)
        await self._ask_model()

    async def _by_simple_rules(self, text: str) -> ToolOutcome | None:
        """Requests to stop or to delete, and a plain consent. None: the model decides."""
        lang = self._lang
        if is_erase_request(text, lang):
            return await self._tools.erase()
        if is_stop_request(text, lang):
            return await self._tools.stop(self._heard(), self.phase)
        if self._probing:                              # "yes" does not answer the survey here
            value = self._to_confirm
            return await self._tools.confirm(value, self._heard()) if (
                value is not None and is_plain_yes(text, lang)) else None
        if self.phase == "consent":
            agreed = plain_consent(text, lang)
            if agreed is None:
                return await self._other_language(text)
            return await self._consent(agreed, method="voice", path="rules")
        if self.phase == "wrap_up":
            if is_nothing_to_change(text, lang):
                return await self._tools.complete()
            if plain_consent(text, lang):
                return self._which_answer()
            return None
        if self._settings.fast_path == "exact" and self._question.type != "open_short":
            return await self._plain_answer()
        return None

    # ---------- the announcement ----------

    def _opening_left(self, at: float) -> float:
        """Seconds of the announcement and the consent text still to be played. Endless when
        nothing is being played: after a lost connection, they start again."""
        ends_at = self._ledger.ends_at()
        return float("inf") if ends_at is None else ends_at - at

    async def _opening_heard(self) -> None:
        """Everything was played. From now on a yes counts."""
        self._opening = False
        self._disarm("playback", "voice_off")
        self._ledger.finished()
        self.floor = "listening"
        await self._desk.announcement_heard()
        self._note("The app read the announcement and the consent text, and asked whether the "
                   "caller agrees to take part.")
        self._window = Heard(None, asked_at=utcnow(), asked_clock=self._clock())

    async def _words_over_opening(self, said: Utterance) -> bool:
        """Words said during the announcement. True when nothing more is to be done now: only a
        no, a request to delete or another language are acted on before the end."""
        if self._opening_left(said.at) <= EARLY_YES_S:
            await self._opening_heard()
            return False
        text, lang = said.text, self._lang
        if is_erase_request(text, lang):
            outcome = await self._tools.erase()
        elif (switched := await self._other_language(text)) is not None:
            outcome = switched
        elif is_stop_request(text, lang) or plain_consent(text, lang) is False:
            outcome = await self._tools.stop(self._heard(), self.phase)
        else:
            # The rest of the text comes before our answer: that wait is not a response time.
            if is_small_talk(text, lang):
                pass
            elif plain_consent(text, lang):
                self._early_yes = said.at, said
            else:
                self._kept.append(said)
            return True
        self._new_turn(said.at, "rules")
        await self._apply(outcome, note=True)
        return True

    async def _after_opening(self) -> None:
        await self._opening_heard()
        kept, self._kept = tuple(self._kept), []
        agreed, self._early_yes = self._early_yes, None
        if kept and (self._agent is not None or agreed is None):
            # A question first. The app asks for their agreement again after the answer.
            self._window = replace(self._window, utterances=kept)
            await self._answer_to(kept, self._clock())
        elif agreed is None:
            self._wait_for_caller()
        elif self._voice_off_at is None or agreed[0] < self._voice_off_at:
            await self._say((notice("early_answer", self._lang),))
        else:
            # The voice had stopped before this yes, and did not start again: the text was over.
            at, said = agreed
            self._window = replace(self._window, utterances=(said,) if said else ())
            self._new_turn(at, "rules" if said else "keypad")
            await self._apply(await self._consent(
                True, method="voice" if said else "dtmf", path=self._turn.path), note=True)

    # ---------- interruptions ----------

    async def _interrupted(self, event: Interrupted) -> None:
        """The caller talks over the app, and Twilio has stopped the voice."""
        if self._opening or self.phase == "closing":
            return                                     # these cannot be cut
        now, played = self._clock(), event.played
        ours = bool(played) and self._ledger.follows(played)
        if now - self._key_at < REACTION_S and not ours:
            return                                     # the key had stopped the voice already
        if self.floor != "speaking":
            self._cut_in = True
            if self._ledger.began_at() is not None:    # over "One moment", for example
                self._ledger.cut(played)
            self._caller_talks()
            return
        began = self._ledger.began_at()
        if played and not ours and began is not None and now - began < REACTION_S:
            return                                     # about the sentence before this one
        self._cut_in = True
        if not played and (event.after_ms or 0) >= 1000 * REACTION_S:
            played = None                              # it did play something: estimate how much
        await self._cut(played)
        self._arm("after_cut", AFTER_CUT_S)

    async def _cut(self, played: str | None, *, by_key: bool = False) -> None:
        """What the app was saying stops here. The model learns what was heard; nothing that was
        already said to it is changed."""
        report = self._last_cut = self._ledger.cut(played)
        self._disarm("playback", "voice_off")
        self._reading = None
        answering = self._speaker.streaming
        self._cancel_request()
        if answering:
            self._publish(SpokenItem("reply", self._speaker.spoken))
        await self._speaker.abandon()
        self.floor = "listening"
        hidden = not self._words_are_public() and {"reply", "ack"} & set(report.kinds)
        self._emit("agent.interrupted", {
            "heard": None if hidden else report.text, "kind": report.kind,
            "step_id": report.step_id, "question_fraction": round(report.question_fraction, 2),
            "exact": report.exact})
        if self._probing:                              # a value they did not hear is not confirmed
            self._desk.said_back(report.text, self._heard())
            if report.share < HEARD_ENOUGH:
                self._to_confirm = None
        if answering:
            self._keep_heard(report.reply)
        elif not by_key:
            self._note(self._what_was_heard(report))
        self._report_latency(final=True)

    @staticmethod
    def _what_was_heard(report: HeardReport) -> str:
        """For the model. Its own words are counted, not quoted (see `_note`)."""
        if report.kind == "reply":
            words = len(report.reply.split())
            return ("The caller cut in. They had heard only the first "
                    f"{words} word{'s' * (words > 1)} of your last reply." if words
                    else "The caller cut in before hearing your last reply.")
        if report.kind == "ack":
            return "The caller cut in during the acknowledgement. They had heard nothing after it."
        heard = report.fixed if len(report.fixed) <= 160 else f"... {report.fixed[-140:]}"
        return (f'The caller cut in. They had heard: "{heard}".' if heard
                else "The caller cut in before hearing the last sentence of the app.")

    def _keep_heard(self, text: str) -> None:
        """What was heard of a reply that will never end goes into the history as words of the
        model, not into a note."""
        assert self._agent is not None
        if text.strip():
            self._agent.history.commit_heard(text)
            self._facts_told()
            self._note("The caller spoke again before the end of that reply. They heard only "
                       "these words of it. The rest was dropped.")
        else:
            self._note("You had begun to answer when the caller spoke again. They heard nothing "
                       "of that reply. It was dropped.")

    async def _nothing_after_cut(self) -> None:
        """A cough, or a noise in the room: ask again, unless the question was almost over."""
        self._cut_in = False
        cut = self._last_cut
        if cut is None or (cut.kind == "question" and cut.question_fraction >= HEARD_ENOUGH):
            self._wait_for_caller()
            return
        self._turn = None
        self._note("They said nothing more. The app asked again what was open.")
        await self._say(self._open_items())

    def _cancel_request(self) -> None:
        """The reply in progress is not wanted any more, and nothing of it is kept."""
        if self._request and self._finished_reply is None:
            self._pay(DROPPED_REQUEST)
        self._request = 0
        self._finished_reply = None
        self._disarm("filler")
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _drop_request(self, *, by_key: bool = False) -> None:
        """The caller went on before the model had finished."""
        begun = self._speaker.spoken.strip() if self._speaker.streaming else ""
        if begun and by_key:                           # a key stops the voice
            await self._cut(None, by_key=True)
            return
        self._cancel_request()
        if begun:
            # Twilio reported no cut: what was sent is still played, before what we say next.
            self._publish(SpokenItem("reply", begun))
            self._keep_heard(begun)
        await self._speaker.abandon()

    # ---------- the model ----------

    def _arm_filler(self) -> None:
        """One deadline for the whole turn, counted from the caller's last words: neither a second
        request nor a noise gives the model more time."""
        turn = self._turn
        if (self._settings.filler_ms and turn is not None and not turn.filler
                and not turn.clock.marked("first_speech")):
            self._arm("filler", max(0.0, self._settings.filler_ms / 1000 - turn.clock.elapsed()))

    async def _say_filler(self) -> None:
        turn = self._turn
        if self._speaker.streaming:
            return                                     # the reply has begun: only a moment more
        if self.floor == "thinking" and not self._talking and turn is not None:
            turn.filler = True
            await self._say((SpokenItem("filler", phrase("filler", self._lang)),), lead=True)

    async def _ask_model(self) -> None:
        agent, turn = self._agent, self._turn
        assert agent is not None and turn is not None
        turn.rounds += 1
        agent.history.set_facts(self._facts)
        self._facts_sent = len(self._facts)
        self._requests += 1
        self._request = self._requests
        self._reply_size, self._clipped = 0, False
        self.floor = "thinking"
        turn.clock.mark("request")
        self._arm_filler()
        self._task = self._spawn(self._pump(self._request, agent.reply()))

    async def _pump(self, number: int, events: AsyncIterator[AgentEvent]) -> None:
        """Move what the model says into the mailbox."""
        try:
            async with aclosing(events) as stream:  # type: ignore[type-var]
                async for event in stream:
                    self._post(AgentSignal(number, event))
        except Exception as error:  # noqa: BLE001
            logger.error("call %s: unexpected %s", self.call.call_ref, _where(error))
            self._post(AgentSignal(number, ReplyFailed("api_error")))

    def _pay(self, usage: Usage) -> None:
        self._usage += usage
        if self._on_usage is not None:
            self._on_usage(usage)

    async def _from_model(self, event: AgentEvent) -> None:
        assert self._turn is not None
        if isinstance(event, (Reply, ReplyFailed)):
            self._pay(event.usage)
            if self._talking:
                self._finished_reply = event           # not used before we know what they say
            else:
                await self._reply_finished(event)
            return
        self._turn.clock.mark("first_output")
        if isinstance(event, SpeechDelta):
            await self._stream(event.text)

    async def _stream(self, text: str) -> None:
        """Pass on the words of the model as they come, up to a reasonable length."""
        if self._clipped:
            return
        room = MAX_REPLY_CHARS - self._reply_size
        self._reply_size += len(text)
        if len(text) > room:
            end = _SENTENCE_END.search(text, max(0, room))
            if end is not None or self._reply_size > 2 * MAX_REPLY_CHARS:
                self._clipped = True
                text = text[:end.end() if end else max(0, room)]
        await self._speaker.stream(text)
        self._voice_started()

    def _voice_started(self) -> None:
        """Called after some text of the model may have been sent."""
        if self._speaker.streaming and self._speaker.spoken.strip():
            self._disarm("filler")
            self.floor = "speaking"
            if self._turn is not None:
                self._turn.clock.mark("first_speech")

    async def _reply_finished(self, reply: Reply | ReplyFailed) -> None:
        assert self._agent is not None and self._turn is not None
        self._request = 0
        self._task = None
        self._disarm("filler")
        if isinstance(reply, ReplyFailed):
            await self._reply_failed(reply)
            return
        self._failed_turns = 0
        if self._mode != "llm":
            self._set_mode("llm", "recovered")
        self._turn.keep(reply)
        self._agent.history.commit(reply)
        self._facts_told()
        if reply.tool_call is None:
            await self._spoken_reply(reply)
        else:
            await self._tool_called(reply, reply.tool_call)

    async def _tool_called(self, reply: Reply, call: ToolCall) -> None:
        assert self._agent is not None and self._turn is not None
        history = self._agent.history
        self._turn.tool = call.name
        outcome = await self._tools.run(
            call, self._heard(), phase=self.phase,
            already_spoke=self._speaker.streaming and bool(self._speaker.spoken.strip()))
        history.add_result(call.id, outcome.result, is_error=outcome.is_error,
                           needs_model=outcome.needs_model)
        for extra in reply.extra_tool_ids:
            history.add_result(extra, "Not run. Call one tool at a time.", is_error=True)
        if outcome.reply is not None and outcome.reply.reason == "consent_unclear":
            failed = await self._consent_failed()
            outcome = failed if failed.close else outcome
        await self._apply(outcome)

    async def _spoken_reply(self, reply: Reply) -> None:
        """The model spoke. If it asked something, wait for the caller; if not, the app asks again
        what is open."""
        if not self._speaker.streaming:
            await self._stream(reply.text)             # a client that does not stream
        asks = reply.text.rstrip().endswith("?") and not self._clipped
        if self._clipped:
            self._note("Your last reply was too long for the phone: only its beginning was "
                       "spoken.")
        if asks:
            self._window = replace(self._window, probes=self._window.probes + 1)
            self._desk.said_back(self._speaker.spoken, self._heard())
        if self.phase == "interview" and self._turns_here > TURNS_BEFORE_KEYPAD:
            moved_on = await self._count_failure("not_understood")
            if moved_on is not None:
                await self._apply(moved_on, note=True)
                return
        await self._say(() if asks else self._open_items(), asks=asks)

    async def _reply_failed(self, failed: ReplyFailed) -> None:
        """The app takes over for this turn (section 11.5)."""
        assert self._agent is not None and self._turn is not None
        history = self._agent.history
        if failed.reason == "refusal":
            history.drop_words()
            self._window = replace(self._window, utterances=())
            self._note("The last words of the caller could not be processed and were left out, "
                       "with what you had begun to answer. The app went back to the survey.")
            await self._say((notice("back_to_survey", self._lang), *self._open_items()))
            return
        if self._speaker.streaming and self._speaker.spoken.strip():
            history.commit_heard(self._speaker.spoken)
            self._facts_told()
            self._note("A technical problem cut that reply. The caller heard only these words of "
                       "it.")
        self._failed_turns += 1
        if self._failed_turns >= FAILED_TURNS_BEFORE_REST:
            history.drop_words()                       # they will be old when it is asked again
            self._resting, self._agent = self._agent, None
            self._back_at = self._turns + TURNS_OF_REST + 1
            if self._mode != "rules":
                self._set_mode("rules", failed.reason)
        self._turn.path = "rules"
        await self._apply(await self._without_model("model_down"), note=True)

    def _model_ready(self) -> bool:
        """Whether to ask the model. After a rest it gets another try: an outage may be short, and
        a call without the model is a poorer one."""
        if self._resting is not None and self._turns >= self._back_at:
            self._agent, self._resting = self._resting, None
        return self._agent is not None

    def _set_mode(self, mode: str, reason: str) -> None:
        self._mode = mode
        self._plan_review()
        self._emit("call.mode", {"mode": mode, "reason": reason})

    # ---------- without the model ----------

    async def _without_model(self, cause: str) -> ToolOutcome:
        """Plain answers, and the few requests that a pattern can recognize."""
        said = self._window.last()
        text, lang = said.text if said else "", self._lang
        switched = await self._other_language(text)
        if switched is not None:
            return switched
        if asks_to_repeat(text, lang):
            return await self._tool("repeat_question", form="full")
        if self.phase == "consent":
            return await self._consent_failed()
        if self._question is None:
            if self._agent is None:
                return await self._tools.complete()    # a correction needs the model
            return ToolOutcome("The app had a technical problem, and asked again whether they "
                               "want to change an answer.", window=self._heard(),
                               speech=(notice("technical_problem", lang),
                                       notice("anything_else", lang)))
        if asks_why(text, lang):
            return await self._tool("explain_question", step_id=self._question.step_id)
        if not (self._probing and self._question.type == "yes_no"):
            recorded = await self._plain_answer()
            if recorded is not None:
                return recorded
        return await self._unclear(cause)

    async def _plain_answer(self) -> ToolOutcome | None:
        """The last words, when they are an answer that needs no interpretation."""
        said, question, lang = self._window.last(), self._question, self._lang
        step = self._q.step(question.step_id) if question else None
        proposal = plain_answer(step, said.text, lang) if step and said else None
        if proposal is None:
            return None
        reply = await self._desk.answer(proposal, self._heard(), path="rules")
        if reply.reason == "question_not_heard" and reply.question is not None:
            return ToolOutcome("The caller answered before hearing the question. The app finished "
                               "it.", window=self._heard(), reply=reply,
                               speech=(notice("let_me_finish", lang),
                                       question_item(reply.question, form="full", lang=lang)))
        return self._accepted(reply) if reply.ok else None

    async def _tool(self, name: str, **fields: str) -> ToolOutcome:
        """What a tool does, asked by a rule or by a key."""
        return await self._tools.run(ToolCall("", name, dict(fields)), self._heard(),
                                     phase=self.phase, already_spoke=False)

    async def _other_language(self, text: str) -> ToolOutcome | None:
        """The caller wants the other language, or speaks it. None when they do not, or when the
        survey cannot go on in it."""
        other = language_request(text, self._lang)
        if other is None:
            return None
        outcome = await self._tool("switch_language", language=other)
        return None if outcome.needs_model else outcome

    def _accepted(self, reply: DeskReply, *, how: str = "") -> ToolOutcome:
        """An answer taken by a rule or by a key."""
        wrap_up = self._tools.wrap_up
        return ToolOutcome(
            answer_note(reply, wrap_up=wrap_up, how=how), reply=reply,
            speech=after(reply, lead="", lang=self._lang, wrap_up=wrap_up),
            close=None if reply.question or wrap_up else "completed")

    def _which_answer(self) -> ToolOutcome:
        return ToolOutcome("The caller wants to change an answer. The app asked which one.",
                           speech=(notice("which_answer", self._lang),), window=self._heard(),
                           asks=True)

    async def _consent(self, agreed: bool, *, method: str, path: AnswerPath) -> ToolOutcome:
        """A plain yes or no, in words or by key."""
        if not agreed and method == "voice":
            return await self._tools.stop(self._heard(), self.phase)
        reply = await self._desk.record_consent(agreed, self._heard(), method=method, path=path)
        if not reply.ok:
            return ToolOutcome("The app started the announcement again.",
                               speech=self._desk.opening(), window=self._heard(), reply=reply)
        if not agreed:
            return ToolOutcome("The caller declined. The app said goodbye.", reply=reply,
                               speech=(closing(reply.closing_text),), close="refused")
        accepted = self._accepted(reply)
        return replace(accepted, result=f"The caller agreed to take part. {accepted.result}")

    async def _consent_failed(self, *, silent: bool = False) -> ToolOutcome:
        """No clear yes or no. After the third time, a polite end."""
        self._consent_failures += 1
        if self._consent_failures < CONSENT_FAILURES:
            return ToolOutcome("There was no clear yes or no. The app said how to answer.",
                               speech=(notice("consent_how", self._lang),), window=self._heard())
        reply = await self._desk.close("silence")
        text = phrase("goodbye_silence" if silent else "goodbye_unclear", self._lang)
        return ToolOutcome("There was no agreement. The app said goodbye.", reply=reply,
                           speech=(closing(text),), close="silence")

    async def _count_failure(self, cause: str) -> ToolOutcome | None:
        """The engine counts one failed turn. After the last one allowed it leaves the question
        without an answer: then, what comes next."""
        question = self._question
        assert question is not None
        reply = await self._desk.unclear(self._heard(), cause=cause)
        self._failures_here += 1
        if not reply.ok or reply.same_question:
            return None
        lang = self._lang
        note = f"{question.step_id} was left without an answer."
        if reply.question is None and not self._tools.wrap_up:
            return ToolOutcome(f"{note} The app said goodbye.", reply=reply, close="completed",
                               speech=(closing(reply.closing_text),))
        then = (question_item(reply.question, form="full", lang=lang) if reply.question
                else notice("anything_to_change", lang))
        return ToolOutcome(f"{note} {answer_note(reply, wrap_up=self._tools.wrap_up)}",
                           speech=(notice("ack_skip", lang), then), reply=reply)

    async def _unclear(self, cause: str, *, menu: bool = False) -> ToolOutcome:
        """This turn gave nothing. `cause`: silence, bad_key, not_understood or model_down."""
        lang, question = self._lang, self._question
        if self.phase == "consent":
            return await self._consent_failed()
        if question is None:
            return ToolOutcome("The app did not understand, and asked again whether they want to "
                               "change an answer.", window=self._heard(),
                               speech=(notice("not_understood", lang),
                                       notice("anything_else", lang)))
        moved_on = await self._count_failure(cause)
        if moved_on is not None:
            return moved_on
        menu = (menu or cause == "model_down" or self._failures_here >= FAILURES_BEFORE_KEYPAD
                or self._turns_here >= TURNS_BEFORE_KEYPAD)
        lead: tuple[SpokenItem, ...]
        if cause == "bad_key" and question.type == "numeric":
            lead = (SpokenItem("notice", out_of_range(question, lang)),)
        elif cause == "bad_key":
            lead, menu = (), True
        elif cause == "silence":
            there = "not_heard" if question.type == "yes_no" else "still_there"
            lead = () if menu else (notice(there, lang),)
        else:
            lead = (notice("technical_problem" if cause == "model_down" else "not_understood",
                           lang),)
        return ToolOutcome(
            f"No answer was taken. The app asked {question.step_id} again.", window=self._heard(),
            speech=(*lead, question_item(question, form="keypad" if menu else "short", lang=lang)))

    # ---------- decisions ----------

    async def _apply(self, outcome: ToolOutcome, *, note: bool = False) -> None:
        """Carry out a decision, whoever took it: the model, a rule or a key. `note`: the model
        does not know about it yet."""
        if note:
            self._note(outcome.result)
        if outcome.close is not None:
            await self._say_goodbye(outcome.speech, outcome.close)
            return
        if outcome.language is not None:
            await self._change_language(outcome.language)
        self._follow(outcome.reply)
        self._window = outcome.window or self._empty_window()
        if not outcome.needs_model:
            await self._say(outcome.speech, asks=outcome.asks)
            self._to_confirm = outcome.to_confirm
            return
        assert self._turn is not None
        if outcome.speech or self._speaker.streaming:
            await self._say(outcome.speech, lead=True)
        can_ask = self._agent is not None and self._agent.history.can_ask()
        if can_ask and self._turn.rounds < MODEL_CALLS_PER_TURN:
            await self._ask_model()
        else:
            await self._apply(await self._unclear("not_understood", menu=True), note=True)

    def _follow(self, reply: DeskReply | None) -> None:
        """Keep up with the engine: the open question, then the phase."""
        if reply is None:
            return
        before, self._question = self._question, reply.question
        step_id = self._question.step_id if self._question else None
        if reply.recorded is not None or step_id != (before.step_id if before else None):
            self._turns_here = self._failures_here = 0
        if self._question is not None:
            self._agreed = True
            self._set_phase("interview")
        elif reply.ok and reply.finished:
            self._set_phase("wrap_up")

    async def _change_language(self, language: Lang) -> None:
        """The first text in the new language replaces what can be replaced. The rest, such as an
        announcement, is played to its end: nothing in Twilio's documentation says that it stops.
        What was asked must be heard again."""
        if self._speaker.streaming:
            await self._say((), lead=True)
        self._ledger.new_cycle()
        if self._question is not None:
            self._ledger.forget(self._question.step_id)
        self._speaker.set_language(language)
        await self._tell_language(language)
        self._emit("call.language", {"language": language})

    async def _tell_language(self, language: Lang) -> None:
        await self._send(language_message(self._settings.locales[language].code,
                                          hints=option_hints(self._q, language)))

    def _open_items(self) -> tuple[SpokenItem, ...]:
        """What is still open, asked again. After a cut, a question that was hardly heard is
        spoken in full."""
        lang, question = self._lang, self._question
        if self.phase == "consent":
            return (notice("consent_again", lang),)
        if question is None:
            return (notice("anything_else", lang),)
        if (self._turns_here >= TURNS_BEFORE_KEYPAD
                or self._failures_here >= FAILURES_BEFORE_KEYPAD):
            return (question_item(question, form="keypad", lang=lang),)
        short = self._ledger.question_fraction(question.step_id) >= HEARD_ENOUGH
        return (question_item(question, form="short" if short else "full", lang=lang),)

    # ---------- the keypad ----------

    async def _key(self, digit: str, at: float) -> None:
        """Keys go to the engine without the model, at any moment of the call."""
        if self.phase == "closing":
            return
        self._talking = self._cut_in = False
        self._disarm("hold", "silence", "after_cut", "resume", "digits")
        self._silences = 0
        self._key_at = at
        if self._opening and digit not in ("29" if len(self._q.languages) > 1 else "2"):
            if self._opening_left(at) > EARLY_YES_S:
                if digit == "1":
                    self._early_yes = at, None
                self._show_keys(digit, accepted=False)
                if self.floor == "listening":
                    self._wait_for_caller()
                return
            await self._opening_heard()
        if self._request:
            await self._drop_request(by_key=True)
        if self.floor == "speaking" and not self._opening:
            if self._ledger.playing():
                await self._cut(None, by_key=True)
            else:
                self._ledger.finished()
                self._disarm("playback")
        await self._act(self._keypad.press(digit, phase=self.phase, question=self._question),
                        digit)

    def _show_keys(self, digits: str, *, accepted: bool) -> None:
        """Tell the live page which keys were pressed. Someone may type a number of their own:
        only the keys that mean something are shown."""
        if self._agreed or digits in OPENING_KEYS:
            shown = digits if accepted or not self._agreed else None
            self._emit("keypad.input", {"digits": shown, "accepted": accepted})

    async def _digits_paused(self) -> None:
        await self._act(self._keypad.pause(), "")

    async def _act(self, action: KeyAction, digit: str) -> None:
        if action.kind == "wait":
            self.floor = "listening"
            if action.digits:
                self._arm("digits", self._settings.keypad_pause_ms / 1000)
            else:
                self._wait_for_caller()
            return
        question = self._question
        if (action.kind == "submit" and question is not None and question.type == "numeric"
                and not (question.minimum or 0) <= int(action.digits)
                <= (question.maximum if question.maximum is not None else float("inf"))):
            action = replace(action, kind="invalid")
        self._new_turn(self._key_at, "keypad")
        if self.phase == "interview":
            self._turns_here += 1
        self._show_keys(action.digits or digit, accepted=action.kind != "invalid")
        await self._apply(await self._from_keys(action), note=True)

    async def _from_keys(self, action: KeyAction) -> ToolOutcome:
        lang, question = self._lang, self._question
        if action.kind in ("yes", "no"):
            yes = action.kind == "yes"
            if self.phase == "consent":
                return await self._consent(yes, method="dtmf", path="keypad")
            return self._which_answer() if yes else await self._tools.complete()
        if action.kind == "language":
            return await self._tool("switch_language", language="en" if lang == "fr" else "fr")
        if action.kind == "repeat":
            return await self._tool("repeat_question", form="full")
        if question is not None and action.kind in ("skip", "submit"):
            if action.kind == "skip":
                reply = await self._desk.answer(Proposal(question.step_id, "refused"),
                                                self._heard(), method="dtmf", path="keypad")
            else:
                reply = await self._desk.keypad(action.digits, self._heard())
            if reply.ok:
                return self._accepted(reply, how=" by keypad")
        if self.phase == "wrap_up":
            return ToolOutcome("The caller pressed a key that means nothing here. The app said "
                               "which keys to use.", window=self._heard(),
                               speech=(notice("wrap_up_keys", lang),))
        if question is not None and question.type == "open_short":
            return ToolOutcome("The caller pressed a key. The app asked them to speak.",
                               window=self._heard(), speech=(notice("say_it", lang),))
        return await self._unclear("bad_key")

    # ---------- silence and time ----------

    def _wait_for_caller(self) -> None:
        """Twilio says nothing when the caller is silent, so the app counts."""
        if self._opening or self._unsaid:              # lost with the connection: say it again
            self._arm("resume", RESUME_S)
            return
        short = self.phase == "wrap_up" and not self._probing
        self._arm("silence", WRAP_UP_SILENCE_S if short else self._settings.silence_s)

    async def _playback_over(self) -> None:
        """By our estimate, everything has been heard."""
        self._disarm("playback", "voice_off")
        if self.phase == "closing":
            await self._hang_up()
        elif self._opening:
            await self._after_opening()
        else:
            self._ledger.finished()
            self.floor = "listening"
            self._report_latency(final=True)
            self._wait_for_caller()

    async def _silence(self) -> None:
        self._silences += 1
        self._turn = None                              # the caller did nothing: no response time
        if self.phase == "consent":
            outcome = await self._consent_failed(silent=True)
        elif self.phase == "wrap_up":
            if self._probing:
                await self._say(self._open_items())
                return
            outcome = await self._tools.complete()
        elif self._silences >= SILENCES:
            reply = await self._desk.close("silence")
            outcome = ToolOutcome("The caller was silent. The app said goodbye.", reply=reply,
                                  speech=(closing(phrase("goodbye_silence", self._lang)),),
                                  close="silence")
        else:
            outcome = await self._unclear("silence")
        await self._apply(outcome, note=True)

    async def _time_almost_over(self) -> None:
        self._time_is_short = self._late = True
        self._plan_review()
        self._note("Less than a minute is left."
                   + ("" if self.phase == "wrap_up" else " There will be no final review."))

    async def _out_of_time(self) -> None:
        await self._drop_request()
        if self.phase == "wrap_up":
            outcome = await self._tools.complete()
        else:
            reply = await self._desk.close("max_duration")
            outcome = ToolOutcome("The time was over.", reply=reply, close="max_duration",
                                  speech=(closing(phrase("out_of_time", self._lang)),))
        await self._apply(outcome)

    async def _hard_stop(self) -> None:
        """The last guard: whatever the call is doing, it ends here. An open call costs money."""
        logger.warning("call %s: still open long after its time limit", self.call.call_ref)
        await self._send(end_message({"reason": "max_duration"}))
        await self._finish(self._reason if self.phase == "closing" else "max_duration")

    # ---------- the end ----------

    async def _say_goodbye(self, speech: Sequence[SpokenItem], reason: CloseReason) -> None:
        """The interview is already closed in the database: a hang-up from here on loses
        nothing."""
        self._cancel_request()
        self._opening = False
        self._disarm(*(self._armed - {"hard_stop"}))
        if self.phase == "closing" and "erased" in (self._reason, reason):
            reason = "erased"
        said_already = self.phase == "closing" and self.floor == "listening"
        self._reason = reason
        self._set_phase("closing")
        if self._socket is None:
            await self._finish(reason)
        elif said_already:
            self._arm("grace", HANG_UP_S)              # `end` is sent: too late to speak
        else:
            await self._say(speech)

    async def _hang_up(self) -> None:
        self._ledger.finished()
        self.floor = "listening"
        self._report_latency(final=True)
        await self._send(end_message({"reason": self._reason}))
        self._arm("grace", HANG_UP_S)

    async def _waited_enough(self) -> None:
        """No new socket came, or Twilio did not close this one after `end`."""
        await self._finish(self._reason if self.phase == "closing" else "error")

    async def _stopped(self, reason: CloseReason) -> None:
        if self.phase == "closing":
            if reason != "restart":
                await self._finish(self._reason)
        elif reason == "restart" and self._socket is not None:
            await self._drop_request()
            await self._desk.close("restart")
            await self._say_goodbye((closing(phrase("restart", self._lang)),), "restart")
        else:
            await self._finish(reason)

    async def _give_up(self) -> None:
        """After an unexpected error: apologize once, then end whatever happens."""
        if not self._broken and self.phase not in ("closing", "closed"):
            self._broken = True
            try:
                await self._speaker.abandon()
                await self._desk.close("error")
                await self._say_goodbye((closing(phrase("connection_lost", self._lang)),),
                                        "error")
                return
            except Exception as error:  # noqa: BLE001
                logger.error("call %s: unexpected %s", self.call.call_ref, _where(error))
        await self._finish(self._reason if self.phase == "closing" else "error")

    async def _finish(self, reason: CloseReason) -> None:
        """The call is over. Never raises: the last thing to do is to say how it ended."""
        self._cancel_request()
        self._disarm(*tuple(self._armed))
        self._report_latency(final=True)
        disposition, answered = "breakoff", 0
        try:
            await self._desk.close(reason)             # no effect when it is already closed
            disposition = await self._desk.disposition()
            answered = len(await self._desk.answers())
        except Exception as error:  # noqa: BLE001
            logger.error("call %s: unexpected %s", self.call.call_ref, _where(error))
        for lang, (chars, seconds) in self._pace.items():
            if chars >= MEASURED_CHARS:
                logger.info("call %s: the voice reads %.1f characters a second in %s "
                            "(NDARA_VOICE_PACE_%s)", self.call.call_ref, chars / seconds,
                            _LANGUAGE_NAMES[lang], lang.upper())
        duration = round(self._clock() - self._began, 1)
        self._ended = SessionEnd(reason, disposition, duration, self._usage)
        self._set_phase("closed")
        self._emit("call.ended", {"reason": reason, "disposition": disposition,
                                  "answered": answered, "total": len(self._q.steps),
                                  "duration_s": duration})
        self._over.set()

    async def _clean_up(self) -> None:
        if self._ended is None:                        # the task was cancelled
            await self._finish("restart")
        self._running = False
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        sockets = [self._socket]
        while not self._mailbox.empty():
            _, event = self._mailbox.get_nowait()
            self._mailbox.task_done()
            if isinstance(event, _Attached):
                sockets.append(event.socket)
        for socket in sockets:
            if socket is not None:
                await socket.close(1000)

    # ---------- the socket ----------

    async def _socket_lost(self, code: int) -> None:
        self._socket = None
        if self.phase == "closing":
            await self._finish(self._reason)
        elif code not in RECONNECT_CODES:
            await self._finish("hangup")
        else:
            await self._pause()
            self._arm("grace", GRACE_S)

    async def _pause(self) -> None:
        """Nothing more goes out for now. The words already heard are kept."""
        self._cancel_request()
        await self._speaker.abandon()
        self._ledger.cut(None)
        self._talking = self._cut_in = False
        self._disarm("playback", "voice_off", "silence", "hold", "after_cut", "digits", "resume")
        self.floor = "listening"

    async def _socket_back(self, socket: RelaySocket) -> None:
        """Twilio reconnected, sometimes before we saw that the first socket was dead."""
        before, self._socket = self._socket, socket
        if before is not None:
            self._spawn(self._close_quietly(before))
        self._spawn(self._read(socket))
        self._disarm("grace")
        self._ignoring_okay = None                     # unknown: the next question sets it again
        if self.phase == "closing":
            await self._hang_up()
            return
        await self._pause()
        self._unsaid = True
        if self._lang != self.call.language:
            await self._tell_language(self._lang)
        self._arm("resume", RESUME_S)

    @staticmethod
    async def _close_quietly(socket: RelaySocket) -> None:
        await socket.close(1000)

    async def _resume(self) -> None:
        """Twilio replayed nothing that we can use: ask again what was open."""
        self._disarm("resume")
        self._turn = None
        if self._opening:
            await self._say(self._desk.opening())
            return
        self._note("The connection was lost for a moment. The app asked again what was open.")
        await self._say(self._open_items())

    async def _info(self, info: RelayInfo) -> None:
        """When the voice starts and stops, and what was played. Twilio does not document the
        content of these messages, so nothing depends on them: they only replace an estimate."""
        now = self._clock()
        voice = _is_on(info.value) if info.name == "agentSpeaking" else None
        if voice:
            self._voice_reported = True
            self._disarm("voice_off")                  # it was only a pause
            if self._voice_on_at is not None:
                self._reading = None                   # in several pieces: it tells no pace
            self._voice_on_at, self._voice_off_at = now, None
            turn = self._turn
            if turn is not None and turn.clock.marked("first_speech"):
                turn.clock.mark("agent_speaking")
                if not self._request:
                    self._report_latency()
            return
        if self.floor != "speaking" or self._request:
            return
        over = self._all_was_played(info)
        near = voice is False and self._about_this_speech() and not self._much_is_left()
        if voice is False and (over or near):
            self._voice_off_at = now
        if over:
            await self._voice_is_done()
        elif near:
            self._arm("voice_off", VOICE_OFF_S)

    async def _voice_stopped(self) -> None:
        """The voice has been off for a moment, near the end of the text by our estimate: it is
        faster than we thought. Without this, a yes to the consent text would be refused."""
        if self.floor == "speaking" and not self._request:
            await self._voice_is_done()

    async def _voice_is_done(self) -> None:
        self._measure_voice()
        if self.phase == "closing":
            self._disarm("voice_off")
            self._arm("playback", REACTION_S)          # `end` must not cut the last word
        else:
            await self._playback_over()

    def _measure_voice(self) -> None:
        """How fast the voice read this speech, for the pace in the settings."""
        if self._reading and self._voice_on_at is not None and self._voice_off_at is not None:
            lang, size = self._reading
            chars, seconds = self._pace.get(lang, (0, 0.0))
            self._pace[lang] = chars + size, seconds + self._voice_off_at - self._voice_on_at
        self._reading = None

    def _about_this_speech(self) -> bool:
        """Whether a report that arrives now can be about the end of the speech in progress. Too
        soon after its beginning, it is about the speech before."""
        began, ends = self._ledger.began_at(), self._ledger.ends_at()
        return (began is not None and ends is not None and self._clock() - began
                >= max(REACTION_S, FASTEST_VOICE * (ends - began)))

    def _all_was_played(self, info: RelayInfo) -> bool:
        """Whether this message says that the speech in progress is over."""
        if not self._about_this_speech():
            return False
        if info.name == "tokensPlayed":
            return isinstance(info.value, str) and self._ledger.ends_with(info.value)
        left = (self._ledger.ends_at() or 0.0) - self._clock()
        whole_text_matters = self._opening or self.phase == "closing"
        return (info.name == "agentSpeaking" and _is_on(info.value) is False
                and left <= (EARLY_YES_S if whole_text_matters else PAUSE_S))
