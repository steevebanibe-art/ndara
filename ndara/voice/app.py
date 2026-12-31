"""The server of the voice line: webhooks and socket of Twilio, and the public page (design,
sections 5, 17 and 18).

One process holds everything. Calls, limits and the live feed are in memory; SQLite keeps the
answers. The log names a call by its public reference, and never quotes anyone.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import traceback
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from ..coding import RulesCoder
from ..engine import InterviewEngine
from ..questionnaire import Questionnaire
from ..storage import Store
from .agent import InterviewAgent
from .config import SOCKET_PATH, VoiceSettings
from .events import FEED_VERSION, EventBus, LiveEvent, TooManyReaders, public, sse_frame
from .interview import InterviewDesk, close_orphans, erase_call, show_words
from .latency import LatencyBook
from .limits import PLACE_S, CallGate
from .protocol import ProtocolError, Setup, parse_inbound
from .results import results_so_far, words_waiting
from .security import (
    Caller,
    SessionTokens,
    TwilioGuard,
    is_owner,
    new_call_ref,
    read_caller,
    visitor_of,
)
from .session import CallSession
from .tools import TOOLS, ToolRunner
from .twiml import ended_twiml, option_hints, refuse_twiml, relay_twiml
from .types import CallInfo, Clock, CloseReason, Lang, LLMClient, RelayClosed

logger = logging.getLogger("ndara.voice.app")

ROOT = Path(__file__).resolve().parents[2]
INCOMING_PATH = "/voice/incoming"
ENDED_PATH = "/voice/ended"

MAX_BODY_BYTES = 64 * 1024
MAX_FRAME_BYTES = 16 * 1024
MAX_FRAMES_PER_S = 50
SETUP_S = 5.0                            # for the first message of a socket
REFUSED = 1008                           # Twilio does not try again after this close code
RESULTS_EVERY_S = 1.0
FORGET_EVERY_S = 3600.0                  # old lines about who has called
HEARTBEAT_S = 15.0                       # a comment on a silent stream, so that proxies keep it
APOLOGY_S = 15.0                         # for the last words on open calls when the server stops
LAST_WRITES_S = 5.0

OWNER_HEADER = "x-ndara-admin-token"
"""Where the owner of the line sends NDARA_ADMIN_TOKEN: never in the address, which gets logged."""

PAGE = "live.html"
STATIC = {"live.js": "text/javascript", "live.css": "text/css", "style.css": "text/css"}

HEADERS = {
    # Only this site and the two font hosts. The page can be shown inside a Hugging Face Space.
    "Content-Security-Policy": "; ".join((
        "default-src 'none'", "script-src 'self'", "connect-src 'self'", "img-src 'self' data:",
        "style-src 'self' https://fonts.googleapis.com", "font-src https://fonts.gstatic.com",
        "base-uri 'none'", "form-action 'none'",
        "frame-ancestors 'self' https://huggingface.co")),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_CHANGES_RESULTS = {"call.consent", "answer.recorded", "answer.corrected", "call.ended",
                    "call.erased"}
_NO_GOODBYE = (None, "error")
"""How a session ended, when the caller did not hear a goodbye or an apology from it."""


def _where(error: BaseException) -> str:
    """An unexpected error, for the log: its type and its place. Its text may quote the caller."""
    frames = traceback.extract_tb(error.__traceback__)
    place = f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""
    return f"{type(error).__name__}{place}"


# --------------------------------------------------------------------------
# One socket of Twilio
# --------------------------------------------------------------------------

class TwilioSocket:
    """A WebSocket as the session wants it (`RelaySocket`). Whatever goes wrong underneath, the
    session sees one thing only: the socket is closed."""

    def __init__(self, websocket: WebSocket) -> None:
        self._websocket = websocket
        self._over = asyncio.Event()
        self._second = 0.0
        self._frames = 0

    async def over(self) -> None:
        """Wait until this socket is of no more use."""
        await self._over.wait()

    async def receive(self) -> str:
        while True:
            try:
                message = await self._websocket.receive()
            except Exception:  # noqa: BLE001  every server has its own errors for this
                raise self._closed(1006) from None
            if message["type"] == "websocket.disconnect":
                raise self._closed(message.get("code") or 1006)
            await self._slow_down()
            text = message.get("text")
            if text is not None and len(text.encode()) <= MAX_FRAME_BYTES:
                return text
            logger.warning("frame ignored: %s", "binary" if text is None else "too large")

    async def send(self, message: dict[str, Any]) -> None:
        text = json.dumps(message, separators=(",", ":"))
        try:
            await self._websocket.send_text(text)
        except Exception:  # noqa: BLE001
            raise self._closed(1006) from None

    async def close(self, code: int = 1000) -> None:
        """Never raises, and never waits long for a network that is gone."""
        with suppress(Exception):
            async with asyncio.timeout(2):
                await self._websocket.close(code)
        self._over.set()

    def _closed(self, code: int) -> RelayClosed:
        """uvicorn reports a lost connection as 1005, "closed without a code". It must be 1006
        for the session, which then waits for Twilio to come back. If the caller did hang up,
        the /voice/ended webhook says so in a moment."""
        self._over.set()
        return RelayClosed(1006 if code == 1005 else code)

    async def _slow_down(self) -> None:
        """Read 50 frames per second at most. Nothing is lost: the next ones wait."""
        now = asyncio.get_running_loop().time()
        if now >= self._second + 1.0:
            self._second, self._frames = now, 0
        self._frames += 1
        if self._frames > MAX_FRAMES_PER_S:
            await asyncio.sleep(self._second + 1.0 - now)


class CallRegistry:
    """The calls in progress, by CallSid."""

    def __init__(self) -> None:
        self._sessions: dict[str, CallSession] = {}

    def add(self, session: CallSession) -> None:
        self._sessions[session.call.call_sid] = session

    def waiting(self, call_sid: str, session_id: str) -> CallSession | None:
        """The call that Twilio reconnects to. Its first socket may still look alive: Twilio
        notices a cut sooner than we do."""
        session = self.get(call_sid)
        if session is None or session.phase == "closed" or session.call.session_id != session_id:
            return None
        return session

    def get(self, call_sid: str) -> CallSession | None:
        return self._sessions.get(call_sid)

    def remove(self, call_sid: str) -> None:
        self._sessions.pop(call_sid, None)

    def active(self) -> tuple[CallSession, ...]:
        return tuple(self._sessions.values())


# --------------------------------------------------------------------------
# One browser
# --------------------------------------------------------------------------

class LiveStream:
    """The answer to a browser that follows the feed: server-sent events, until it leaves or the
    server stops."""

    def __init__(self, bus: EventBus, since: int | None, visitor: str,
                 open_streams: set[asyncio.Task[None]]) -> None:
        self._bus = bus
        self._since = since
        self._visitor = visitor
        self._open_streams = open_streams              # cancelling one of them ends its answer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with self._bus.subscribe(self._since, visitor=self._visitor) as events:
                await self._follow(events, receive, send)
        except TooManyReaders:
            busy = PlainTextResponse("Too many readers", 503, headers={"Retry-After": "30"})
            await busy(scope, receive, send)

    async def _follow(self, events: AsyncIterator[LiveEvent], receive: Receive,
                      send: Send) -> None:
        sending = asyncio.ensure_future(self._send_all(events, send))
        leaving = asyncio.ensure_future(self._left(receive))
        self._open_streams.add(sending)
        try:
            await asyncio.wait({sending, leaving}, return_when=asyncio.FIRST_COMPLETED)
            over = sending.done()                      # the server stops, or needs the place
            if over and not sending.cancelled():
                sending.result()                       # raises its error, if there is one
        finally:
            self._open_streams.discard(sending)
            sending.cancel()
            leaving.cancel()
            await asyncio.gather(sending, leaving, return_exceptions=True)
        if over:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _send_all(self, events: AsyncIterator[LiveEvent], send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-cache, no-transform"),
            (b"x-accel-buffering", b"no"), (b"x-robots-tag", b"noindex")]})
        text = ": connected\n\n"
        while True:
            await send({"type": "http.response.body", "body": text.encode(), "more_body": True})
            try:
                text = sse_frame(await asyncio.wait_for(anext(events), HEARTBEAT_S))
            except TimeoutError:
                text = ": still here\n\n"
            except StopAsyncIteration:
                return

    @staticmethod
    async def _left(receive: Receive) -> None:
        while (await receive())["type"] != "http.disconnect":
            pass


# --------------------------------------------------------------------------
# The line
# --------------------------------------------------------------------------

@dataclass
class _Taken:
    """A call that the webhook has accepted. Kept until Twilio says that it is over."""

    ref: str
    caller_hash: str
    language: Lang                       # the one spoken now
    ended: CloseReason | None = None     # how its session ended


class VoiceLine:
    """What the routes share: the phone line, and what the page shows of it."""

    def __init__(self, settings: VoiceSettings, *, llm: LLMClient | None, store: Store | None,
                 questionnaire: Questionnaire | None, clock: Clock,
                 now: Callable[[], float]) -> None:
        self.settings = settings
        self.status: Literal["ready", "disabled", "misconfigured"] = (
            "misconfigured" if any(p.blocking for p in settings.problems())
            else "ready" if settings.enabled else "disabled")
        self.questionnaire = questionnaire or Questionnaire.load(
            ROOT / settings.questionnaire_path)
        self._languages: tuple[Lang, ...] = tuple(
            lang for lang in ("en", "fr") if lang in self.questionnaire.languages)
        if not self._languages:
            raise ValueError("the questionnaire of the voice line must be in English or French")

        self._own_store = store is None
        self.store = Store(ROOT / settings.db_path) if store is None else store
        self.engine = InterviewEngine(self.store, self.questionnaire, coder=RulesCoder(),
                                      offer_corpus=False)
        orphans = close_orphans(self.store, self.engine)
        if orphans:
            logger.info("%d interviews left open by an earlier process are closed", orphans)

        self.guard = TwilioGuard(settings)
        self.tokens = SessionTokens(clock)
        self.gate = CallGate(settings, self.store, now=now)
        self.registry = CallRegistry()
        self.bus = EventBus()
        self.latency = LatencyBook()
        self.results = self._read_results()
        self._llm, self._clock = llm, clock
        self._hints = {lang: option_hints(self.questionnaire, lang) for lang in self._languages}

        self._taken: dict[str, _Taken] = {}            # by CallSid
        self._shown_limits = self.gate.view()
        self._results_planned = False
        self._results_at = 0.0
        self._erasures = 0
        self._to_erase: set[str] = set()               # calls that go once they are over
        self._state = (-1, b"")                        # last snapshot sent, and its number
        self._tasks: set[asyncio.Task[None]] = set()
        self._streams: set[asyncio.Task[None]] = set()
        self._stopping = self._closed = False

    # ---------- life of the server ----------

    def start(self) -> None:
        if self.status == "ready":
            self._spawn(self._prewarm())
        self._later(FORGET_EVERY_S, self._forget_old)

    async def _forget_old(self) -> None:
        self._later(FORGET_EVERY_S, self._forget_old)
        await asyncio.to_thread(self.gate.forget_old)

    async def close_calls(self) -> None:
        """The server is about to stop: no new call, and a short apology on the open ones. Then
        the pages are let go. Calling it twice does nothing more."""
        self._stopping = True
        calls = self.registry.active()
        if calls:
            logger.info("stopping: apology on %d open calls", len(calls))
            await asyncio.wait([self._spawn(call.stop("restart")) for call in calls],
                               timeout=APOLOGY_S)
        for stream in tuple(self._streams):
            stream.cancel()

    async def shut_down(self) -> None:
        """Let the last writes finish, then close what this server has opened."""
        await self.close_calls()
        with suppress(TimeoutError):
            async with asyncio.timeout(LAST_WRITES_S):
                while self._tasks:
                    await asyncio.wait(self._tasks)
        self._closed = True
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._own_store:
            self.store.close()
        close = getattr(self._llm, "close", None)      # the client of the SDK has one, fakes not
        if close is not None:
            await close()

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[None]:
        """Work that no request waits for. Its errors go to the log."""
        async def quietly() -> None:
            try:
                await work
            except Exception as error:  # noqa: BLE001
                logger.error("in the background: unexpected %s", _where(error))

        task = asyncio.get_running_loop().create_task(quietly())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _later(self, seconds: float, work: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        def begin() -> None:
            if not self._closed:
                self._spawn(work())

        asyncio.get_running_loop().call_later(seconds, begin)

    # ---------- webhooks ----------

    async def _signed_form(self, request: Request) -> dict[str, str]:
        """The fields of a webhook, once it is certain that Twilio sent it."""
        if self.status == "misconfigured":
            raise HTTPException(503)
        body = await request.body()
        form = dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
        path, query = request.scope["path"], request.scope["query_string"].decode("latin-1")
        if not self.guard.webhook_ok(f"{path}?{query}" if query else path, form,
                                     request.headers.get("x-twilio-signature")):
            logger.warning("webhook refused: bad signature")
            raise HTTPException(403)
        return form

    async def incoming(self, request: Request) -> Response:
        """The phone rings: take the call or refuse it."""
        form = await self._signed_form(request)
        if not self.guard.account_ok(form.get("AccountSid", "")):
            logger.warning("webhook refused: another account")
            raise HTTPException(403)
        call_sid = form.get("CallSid", "")
        if not call_sid:
            raise HTTPException(400)
        caller = read_caller(form, self.settings)
        language = self._spoken(caller.language)
        try:
            return _twiml(await self._answer(call_sid, caller, language))
        except Exception as error:  # noqa: BLE001  the caller must hear something, whatever broke
            logger.error("incoming call: unexpected %s", _where(error))
            return _twiml(ended_twiml("failed", language))

    async def _answer(self, call_sid: str, caller: Caller, language: Lang) -> str:
        if self._stopping:                             # the next server answers in a few minutes
            return refuse_twiml("busy", language, spoken=True)
        admission = await asyncio.to_thread(self.gate.admit, call_sid, caller.hash,
                                            hidden=caller.hidden)
        if not admission.ok:
            logger.info("call refused: %s", admission.reason)
            self._show_limits()
            return refuse_twiml(admission.reason, language, spoken=admission.spoken)
        if call_sid not in self._taken:                # Twilio may ask twice for the same call
            self._taken[call_sid] = _Taken(new_call_ref(), caller.hash, language)
            logger.info("call %s: taken, in %s", self._taken[call_sid].ref, language)
        self._later(PLACE_S + 1, partial(self._forget, call_sid))
        self._spawn(self._prewarm())
        self._show_limits()
        return relay_twiml(self.settings, language=language, token=self.tokens.issue(call_sid),
                           hints=self._hints[language])

    async def ended(self, request: Request) -> Response:
        """Twilio is done with the conversation: it ended, the caller hung up, or it failed."""
        form = await self._signed_form(request)
        call_sid, status = form.get("CallSid", ""), form.get("SessionStatus", "")
        taken = self._taken.pop(call_sid, None)
        if taken is None:                              # a call of the process before this one
            language = self._spoken(read_caller(form, self.settings).language)
        else:
            language = taken.language
        if status == "failed":
            code = form.get("ErrorCode", "")
            logger.warning("call %s: failed at Twilio, error %s", taken.ref if taken else "?",
                           code if code.isdecimal() else "without a code")
            if taken is not None and taken.ended not in _NO_GOODBYE:
                status = "ended"                       # they have already heard how it ended
        session = self.registry.get(call_sid)
        if session is not None:
            self._spawn(session.stop("error" if status == "failed" else "hangup"))
        elif taken is not None:
            self._spawn(self._release(call_sid))
        return _twiml(ended_twiml(status, language))

    def _spoken(self, language: Lang) -> Lang:
        """This language, if the questionnaire has it."""
        return language if language in self._languages else self._languages[0]

    async def _forget(self, call_sid: str) -> None:
        """Unless this call is in progress: free its place, and drop what was kept of it."""
        if self.registry.get(call_sid) is None:
            self._taken.pop(call_sid, None)
            await self._release(call_sid)

    async def _release(self, call_sid: str, duration_s: float = 0.0) -> None:
        await asyncio.to_thread(self.gate.release, call_sid, duration_s=duration_s)
        self._show_limits()

    # ---------- the socket ----------

    async def relay(self, websocket: WebSocket) -> None:
        """One socket of Twilio. The call may live longer than its socket: Twilio opens another
        one after a cut."""
        refusal = None
        if self.status == "misconfigured":
            refusal = 503
        elif not self.guard.socket_ok(websocket.headers.get("x-twilio-signature")):
            logger.warning("socket refused: bad signature")
            refusal = 403
        if refusal is not None:
            await websocket.send_denial_response(Response(status_code=refusal))
            return
        await websocket.accept()
        socket = TwilioSocket(websocket)
        try:
            problem = await self._connect(socket)
        except Exception as error:  # noqa: BLE001
            problem = f"unexpected {_where(error)}"
        if problem:
            logger.warning("socket refused: %s", problem)
            await socket.close(REFUSED)
        else:
            await socket.over()

    async def _connect(self, socket: TwilioSocket) -> str | None:
        """Read the first message and give the socket to its call. Returns what is wrong."""
        try:
            async with asyncio.timeout(SETUP_S):
                setup = parse_inbound(await socket.receive())
        except (TimeoutError, RelayClosed, ProtocolError):
            return "no setup message"
        if not isinstance(setup, Setup):
            return "the first message is not a setup"
        if not self.guard.account_ok(setup.account_sid):
            return "another account"
        if self._stopping:
            return "the server is stopping"
        if setup.reconnect:
            waiting = self.registry.waiting(setup.call_sid, setup.session_id)
            if waiting is None:
                return "no call is waiting for it"
            logger.info("call %s: new socket, attempt %d", waiting.call.call_ref, setup.attempt)
            waiting.attach(socket)
            return None
        if not self.tokens.redeem(setup.parameters.get("token", ""), setup.call_sid):
            return "unknown, used or expired token"
        taken = self._taken.get(setup.call_sid)
        if (taken is None or self.registry.get(setup.call_sid) is not None
                or not self.gate.attached(setup.call_sid)):
            return "no place is kept for this call"
        self._begin(setup, taken, socket)
        return None

    def _begin(self, setup: Setup, taken: _Taken, socket: TwilioSocket) -> None:
        """Build the call and let it run on its own."""
        settings, questionnaire = self.settings, self.questionnaire
        call = CallInfo(call_ref=taken.ref, call_sid=setup.call_sid, session_id=setup.session_id,
                        caller_hash=taken.caller_hash, language=taken.language,
                        demo=settings.demo)

        def emit(kind: str, data: dict[str, Any]) -> None:
            self.bus.publish(kind, data, call=taken.ref)
            if kind == "call.started" and self._llm is None:
                emit("call.mode", {"mode": "rules", "reason": "no_model"})
            elif kind == "turn.latency":
                self._spawn(asyncio.to_thread(self.store.log, "voice_latency", desk.interview_id,
                                              call=taken.ref, **data))
            elif kind == "call.language":
                taken.language = data["language"]
            elif kind in _CHANGES_RESULTS:
                self._results_changed(erased=kind == "call.erased")
            if kind == "call.consent" and data["granted"]:
                self.gate.agreed(setup.call_sid)
                self._show_limits()

        desk = InterviewDesk(self.engine, call, emit=emit, public_words=settings.public_words)
        session = CallSession(
            call, socket, desk=desk, agent=self._new_agent(),
            tools=ToolRunner(desk, questionnaire, settings), questionnaire=questionnaire,
            emit=emit, latency=self.latency, settings=settings, clock=self._clock,
            on_usage=partial(self.gate.add_usage, settings.model))
        self.registry.add(session)
        self._spawn(self._carry(session, taken))

    async def _carry(self, session: CallSession, taken: _Taken) -> None:
        """A whole call, whatever happens to its sockets."""
        duration = 0.0
        try:
            end = await session.run()
            taken.ended, duration = end.reason, end.duration_s
            logger.info("call %s: over after %.0f s, %s, %s", taken.ref, end.duration_s,
                        end.reason, end.disposition)
        finally:
            self.registry.remove(session.call.call_sid)
            self._later(PLACE_S + 1, partial(self._forget, session.call.call_sid))
            if taken.ref in self._to_erase:
                self._to_erase.discard(taken.ref)
                await self._erase(taken.ref)
            await self._release(session.call.call_sid, duration)
            logger.info("today: %d calls, about %.2f USD", self.gate.view()["calls_today"],
                        self.gate.spent_today())

    def _new_agent(self) -> InterviewAgent | None:
        if self._llm is None:
            return None
        return InterviewAgent(self._llm, self.questionnaire, self.settings, tools=TOOLS)

    async def _prewarm(self) -> None:
        """Put the long prompt in the model's cache before the first words of a caller."""
        agent = self._new_agent()
        usage = await agent.prewarm() if agent else None
        if usage is not None:
            self.gate.add_usage(self.settings.model, usage)

    # ---------- the page ----------

    def _show_limits(self) -> None:
        limits = self.gate.view()
        if limits != self._shown_limits:
            self._shown_limits = limits
            self.bus.publish("limits", limits)

    def _read_results(self) -> dict[str, Any]:
        return public(results_so_far(self.store, self.questionnaire,
                                     public_words=self.settings.public_words))

    def _results_changed(self, *, erased: bool = False) -> None:
        """Publish the results again, once per second at most."""
        if erased:
            # Results read before this moment may quote the caller: show no words until the
            # next reading, and do not publish one that is under way.
            self._erasures += 1
            self._state = (-1, b"")
            steps = {step: {**figures, "recent": []} if "recent" in figures else figures
                     for step, figures in self.results["steps"].items()}
            self.results = {**self.results, "steps": steps}
        if not self._results_planned:
            self._results_planned = True
            now = asyncio.get_running_loop().time()
            self._later(max(0.0, self._results_at + RESULTS_EVERY_S - now), self._show_results)

    async def _show_results(self) -> None:
        self._results_planned = False
        self._results_at = asyncio.get_running_loop().time()
        erasures = self._erasures
        results = await asyncio.to_thread(self._read_results)
        if erasures == self._erasures:                 # otherwise another reading is planned
            self.results = results
            self.bus.publish("results", results)

    def snapshot(self) -> dict[str, Any]:
        """Everything the page needs before it follows the stream (design, section 17.2)."""
        settings, lang = self.settings, self._spoken(self.settings.default_language)
        feed = self.bus.state()
        return {
            "v": FEED_VERSION, "seq": feed["seq"],
            "server": {"status": self.status, "phone_display": settings.phone_display,
                       "contact": settings.contact,
                       "model": settings.model if self._llm else None},
            "questionnaire": {
                "id": self.questionnaire.id, "title": self.questionnaire.title_for(lang),
                "steps": [{"step_id": step.id, "type": step.type, "text": step.prompt(lang)}
                          for step in self.questionnaire.steps]},
            "calls": feed["calls"], "latency": self.latency.summary(),
            "limits": self.gate.view(), "results": self.results}

    async def state(self, request: Request) -> Response:
        """The snapshot. Whatever changes in it comes with an event, so the same text serves every
        visitor until the next one: many of them must not slow down the calls."""
        self._show_limits()                            # at midnight, they change without a call
        if self._state[0] != self.bus.seq:
            text = json.dumps(self.snapshot(), separators=(",", ":"))
            self._state = (self.bus.seq, text.encode())
        return Response(self._state[1], media_type="application/json",
                        headers={"X-Robots-Tag": "noindex"})

    async def stream(self, request: Request) -> ASGIApp:
        if request.method == "HEAD":
            return Response(media_type="text/event-stream")
        # After a cut, the browser asks for the same address again and adds the last event it saw.
        since = request.headers.get("last-event-id") or request.query_params.get("since", "")
        known = since.isdecimal() and len(since) < 20
        visitor = visitor_of(request.client.host if request.client else None,
                             ",".join(request.headers.getlist("x-forwarded-for")))
        return LiveStream(self.bus, int(since) if known else None, visitor, self._streams)

    async def health(self, request: Request) -> Response:
        return JSONResponse({"ok": True, "voice": self.status,
                             "active_calls": len(self.registry.active())})

    # ---------- the owner of the line ----------

    def _owner_only(self, request: Request) -> None:
        if not self.settings.admin_token:
            raise HTTPException(403, "NDARA_ADMIN_TOKEN is not set on the server")
        if not is_owner(self.settings, request.headers.get(OWNER_HEADER)):
            logger.warning("owner refused: wrong or missing token")
            raise HTTPException(401, "wrong or missing token")

    async def words(self, request: Request) -> Response:
        """The open answers that nobody has read yet."""
        self._owner_only(request)
        return JSONResponse({"waiting": await asyncio.to_thread(words_waiting, self.store,
                                                                self.questionnaire)})

    async def show(self, request: Request) -> Response:
        """Let the results quote the open answers of a call."""
        self._owner_only(request)
        ref = request.path_params["ref"]
        if self._in_progress(ref):
            raise HTTPException(409, "this call is still in progress")
        if not await asyncio.to_thread(show_words, self.store, ref):
            raise HTTPException(404, "no such call, or nothing of it may be shown")
        logger.info("call %s: its words may be quoted", ref)
        self._results_changed()
        return JSONResponse({"call": ref, "shown": True})

    async def erase(self, request: Request) -> Response:
        """Take a call off the page and delete its answers. A call in progress leaves the page at
        once, and its answers are deleted as soon as it is over."""
        self._owner_only(request)
        ref = request.path_params["ref"]
        if self._in_progress(ref):
            self._to_erase.add(ref)
            self.bus.publish("call.erased", {}, call=ref)
            self._results_changed(erased=True)
            return JSONResponse({"call": ref, "erased": False, "off_the_page": True}, 202)
        if not await self._erase(ref):
            raise HTTPException(404, "no such call")
        return JSONResponse({"call": ref, "erased": True, "off_the_page": True})

    def _in_progress(self, ref: str) -> bool:
        return any(session.call.call_ref == ref for session in self.registry.active())

    async def _erase(self, ref: str) -> bool:
        found = await asyncio.to_thread(erase_call, self.store, self.engine, ref)
        if found:
            logger.info("call %s: erased by the owner", ref)
            self.bus.publish("call.erased", {}, call=ref)
            self._results_changed(erased=True)
        return found


def _twiml(document: str) -> Response:
    return Response(document, media_type="text/xml")


# --------------------------------------------------------------------------
# The application
# --------------------------------------------------------------------------

async def _page(request: Request) -> Response:
    return _file(PAGE, "text/html")


async def _static(request: Request) -> Response:
    name = request.path_params["name"]
    if name not in STATIC:
        raise HTTPException(404)
    return _file(name, STATIC[name])


def _file(name: str, media_type: str) -> Response:
    path = ROOT / "web" / "static" / name
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})


async def _not_found(request: Request, error: Exception) -> Response:
    return PlainTextResponse("Not Found", 404)


class _Envelope:
    """Around every answer: the security headers, and no traceback in the log, because the text
    of an error may quote a caller."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        try:
            await self._app(scope, receive, send_with_headers)
        except ClientDisconnect:
            pass
        except Exception as error:  # noqa: BLE001
            logger.error("while answering: unexpected %s", _where(error))
            if scope["type"] == "http" and not started:
                failure = PlainTextResponse("Internal Server Error", 500)
                await failure(scope, receive, send_with_headers)


def create_app(settings: VoiceSettings, *, llm: LLMClient | None = None,
               store: Store | None = None, questionnaire: Questionnaire | None = None,
               clock: Clock | None = None, now: Callable[[], float] | None = None) -> Starlette:
    """The whole server. It never reads the environment.

    Without `llm`, calls run on rules and keypad. The real client is made by `__main__` only, so
    that no test can reach the paid API by accident.
    """
    line = VoiceLine(settings, llm=llm, store=store, questionnaire=questionnaire,
                     clock=clock or time.monotonic, now=now or time.time)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        line.start()
        try:
            yield
        finally:
            await line.shut_down()

    app = Starlette(
        routes=[
            Route(INCOMING_PATH, line.incoming, methods=["POST"]),
            Route(ENDED_PATH, line.ended, methods=["POST"]),
            WebSocketRoute(SOCKET_PATH, line.relay),
            Route("/", _page),
            Route("/live", _page),
            Route("/static/{name}", _static),
            Route("/api/live/state", line.state),
            Route("/api/live/stream", line.stream),
            Route("/health", line.health),
            Route("/api/owner/words", line.words),
            Route("/api/owner/calls/{ref}/show", line.show, methods=["POST"]),
            Route("/api/owner/calls/{ref}/erase", line.erase, methods=["POST"]),
        ],
        # Everything else does not exist, a known address with another method included.
        exception_handlers={405: _not_found},
        middleware=[Middleware(_Envelope),
                    Middleware(RequestBodyLimitMiddleware, max_body_size=MAX_BODY_BYTES)],
        lifespan=lifespan)
    app.router.redirect_slashes = False
    app.state.line = line
    return app
