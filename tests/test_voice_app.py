"""The server of the voice line: the webhooks and the socket of Twilio, the public page, the start.

The real application answers, called directly through ASGI: no port is opened. Time is simulated,
and the model is the fake one. Needs the packages of requirements-voice.txt; skipped without them.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import runpy
import sqlite3
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

try:
    import starlette  # noqa: F401
    import uvicorn  # noqa: F401
except ImportError as missing:
    raise unittest.SkipTest(f"{missing.name} is not installed") from None

from voice_fakes import (  # noqa: E402
    ACCOUNT_SID,
    AUTH_TOKEN,
    CALLER,
    FRENCH_CALLER,
    FULL_ANSWERS,
    FULL_CALL,
    LINE,
    PUBLIC_URL,
    FakeCaller,
    FakeClock,
    FakeLLM,
    FakeSocket,
    FakeTimers,
    Gate,
    OfflineModel,
    VoiceTestCase,
    _LogBook,
    answer,
    food_pulse,
    make_settings,
    script_of,
    sign,
    tool,
)

from ndara.coding import RulesCoder  # noqa: E402
from ndara.engine import InterviewEngine  # noqa: E402
from ndara.models import Channel  # noqa: E402
from ndara.storage import Store  # noqa: E402
from ndara.voice import __main__ as entry  # noqa: E402
from ndara.voice import app as voice_app  # noqa: E402
from ndara.voice.interview import STRATUM  # noqa: E402
from ndara.voice.session import CallSession  # noqa: E402

Q = food_pulse()
NOON = 20_000 * 86400.0 + 43200.0
INCOMING, ENDED, RELAY = "/voice/incoming", "/voice/ended", "/voice/relay"
SOCKET_URL = "wss://voice.example.test/voice/relay"
OWNER = "a-long-test-token-0001"
_count = itertools.count(1)


async def until(condition: Callable[[], Any], what: str = "it never happened") -> None:
    """Wait for something done in the background, five seconds at most."""
    clock = asyncio.get_running_loop().time
    limit = clock() + 5
    while not condition():
        if clock() > limit:
            raise AssertionError(what)
        await asyncio.sleep(0.002)


# --------------------------------------------------------------------------
# HTTP and WebSocket, without a network
# --------------------------------------------------------------------------

def _scope(kind: str, path: str, headers: dict[str, str]) -> dict[str, Any]:
    path, _, query = path.partition("?")
    # The host is not ours: the server must never trust it.
    return {"type": kind, "asgi": {"version": "3.0"}, "http_version": "1.1", "path": path,
            "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
            "headers": [(b"host", b"evil.example.test"),
                        *((k.lower().encode(), v.encode()) for k, v in headers.items())],
            "client": ("203.0.113.7", 50000), "server": ("evil.example.test", 80)}


class Exchange:
    """One HTTP request and its answer, which may never end. It says how long its body is, as
    every client does, unless `chunked`."""

    def __init__(self, app: Any, method: str, path: str, *, body: bytes = b"",
                 headers: dict[str, str] | None = None, chunked: bool = False) -> None:
        self.status = 0
        self.headers: dict[str, str] = {}
        self.over = False
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._to_app.put_nowait({"type": "http.request", "body": body, "more_body": False})
        length = {"Content-Length": str(len(body))} if body and not chunked else {}
        scope = {**_scope("http", path, {**length, **(headers or {})}), "method": method,
                 "scheme": "http"}
        self.task = asyncio.create_task(app(scope, self._to_app.get, self._from_app))

    async def _from_app(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode(): v.decode() for k, v in message["headers"]}
        else:
            self.over = not message.get("more_body", False)
            self._chunks.put_nowait(message.get("body", b""))

    async def read(self) -> str:
        """The next piece of the answer."""
        return (await asyncio.wait_for(self._chunks.get(), 5)).decode()

    async def whole(self) -> Exchange:
        await asyncio.wait_for(asyncio.shield(self.task), 5)
        self.body = b"".join(self._chunks.get_nowait() for _ in range(self._chunks.qsize()))
        return self

    def leave(self) -> None:
        self._to_app.put_nowait({"type": "http.disconnect"})

    @property
    def text(self) -> str:
        return self.body.decode()


class TwilioEnd(FakeSocket):
    """Twilio's end of a WebSocket. `status` is 101 once the app has accepted it."""

    def __init__(self, app: Any, signature: str | None) -> None:
        super().__init__()
        self.status = 0
        self._answered = asyncio.Event()
        headers = {} if signature is None else {"X-Twilio-Signature": signature}
        scope = {**_scope("websocket", RELAY, headers), "scheme": "ws", "subprotocols": [],
                 "extensions": {"websocket.http.response": {}}}
        self._inbox.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(scope, self._to_the_app, self._from_app))

    async def opened(self) -> int:
        await asyncio.wait_for(self._answered.wait(), 5)
        return self.status

    async def refused(self) -> int | None:
        """Wait for the end of a socket that the app does not keep. Returns its close code."""
        await asyncio.wait_for(asyncio.shield(self.task), 5)
        return self.closed_with

    def put(self, message: dict[str, Any] | str | bytes) -> None:
        part = {"bytes": message} if isinstance(message, bytes) else {
            "text": message if isinstance(message, str) else json.dumps(message)}
        self._inbox.put_nowait({"type": "websocket.receive", **part})

    def lose(self, code: int = 1006) -> None:
        if self._gone is None:
            self._gone = code
            self._inbox.put_nowait({"type": "websocket.disconnect", "code": code})
            if self.on_lose is not None:
                self.on_lose()

    async def _to_the_app(self) -> dict[str, Any]:
        if self._reading:                              # the message before this one is handled
            self._inbox.task_done()
            self._reading = False
        message = await self._inbox.get()
        if message["type"] == "websocket.disconnect":
            self._inbox.task_done()
        else:
            self._reading = True
        return message

    async def _from_app(self, message: dict[str, Any]) -> None:
        kind = message["type"]
        if kind == "websocket.accept":
            self.status = 101
        elif kind == "websocket.http.response.start":
            self.status = message["status"]
        elif kind == "websocket.close":
            self.closed_with = message["code"]
        elif kind == "websocket.send":
            if self._gone is not None:
                raise OSError("the connection is closed")
            await self.send(json.loads(message["text"]))
        self._answered.set()


# --------------------------------------------------------------------------
# The server and the people who call it
# --------------------------------------------------------------------------

class Phone:
    """One call: the requests that Twilio makes for it, and the person who speaks."""

    def __init__(self, server: Server, number: str = CALLER) -> None:
        self.server, self.number = server, number
        n = next(_count)
        self.call_sid, self.session_sid = f"CA{n:032x}", f"VX{n:032x}"
        self.token = ""
        self.socket: TwilioEnd | None = None
        self.caller: FakeCaller | None = None
        server.phones.append(self)

    @property
    def form(self) -> dict[str, str]:
        return {"CallSid": self.call_sid, "AccountSid": ACCOUNT_SID, "From": self.number,
                "To": LINE, "Direction": "inbound", "CallStatus": "ringing"}

    async def dial(self) -> ET.Element:
        """The webhook. Returns the TwiML."""
        answered = await self.server.webhook(INCOMING, self.form)
        if answered.status != 200:
            raise AssertionError(f"the webhook answered {answered.status}")
        twiml = ET.fromstring(answered.body)
        token = twiml.find(".//Parameter")
        self.token = "" if token is None else token.get("value", "")
        return twiml

    def setup(self, **changes: Any) -> dict[str, Any]:
        return {"type": "setup", "sessionId": self.session_sid, "callSid": self.call_sid,
                "accountSid": ACCOUNT_SID, "from": self.number, "to": LINE, "direction": "inbound",
                "customParameters": {"token": self.token}, **changes}

    async def open(self, *first: Any, signature: str | None = None) -> TwilioEnd:
        """Open a socket and send its first message, the setup by default."""
        socket = TwilioEnd(self.server.app, signature or sign(SOCKET_URL))
        if await socket.opened() == 101:
            for message in first or [self.setup()]:
                socket.put(message)
        return socket

    async def connect(self) -> str:
        """The socket of the call, up to the first words of the app."""
        self.socket = await self.open()
        self.caller = FakeCaller(self.socket, self.server.clock)
        self.caller.language = "fr-FR" if self.number == FRENCH_CALLER else "en-US"
        await until(lambda: self.caller.cycles, "the app says nothing")
        await self.server.idle()
        if self.socket.task.done():
            raise AssertionError("the server lets go of the socket during the call")
        return self.heard(0)

    async def reconnect(self) -> None:
        setup = self.setup(connectionType="reconnect", reconnectAttempt=1, customParameters={})
        self.socket = await self.open(setup)
        self.caller.connect(self.socket)
        await self.server.idle()

    def heard(self, since: int) -> str:
        return " ".join(c.text.strip() for c in self.caller.cycles[since:])

    async def listen(self) -> None:
        """Hear the app out."""
        while (ends_at := self.caller.ends_at()) is not None:
            await self.server.wait(ends_at - self.server.clock.now)
        await self.server.wait(0.4)

    async def say(self, words: str) -> str:
        """Hear the app out, then speak. Returns what the app says next."""
        await self.listen()
        before = len(self.caller.cycles)
        self.caller.say(words)
        await self.server.idle()
        return self.heard(before)

    async def after(self, status: str = "completed", **more: str) -> ET.Element:
        """Twilio is done with the conversation. Returns the TwiML."""
        answered = await self.server.webhook(ENDED, {**self.form, "SessionStatus": status, **more})
        if answered.status != 200:
            raise AssertionError(f"the webhook answered {answered.status}")
        return ET.fromstring(answered.body)

    async def hang_up(self) -> None:
        self.caller.hang_up()
        await self.after()
        await until(lambda: self.server.line.registry.get(self.call_sid) is None)


class Server:
    """The whole application. Leaving the block stops it, then checks what every test needs: valid
    messages and requests, no unexpected error, no personal data in what it wrote or showed."""

    def __init__(self, *script: Any, model: Any = None, with_model: bool = True,
                 store: Store | None = None, questionnaire: Any = None,
                 expect_errors: bool = False, **settings: Any) -> None:
        self.settings = make_settings(**{"french_prefixes": ("+237",), **settings})
        self.questionnaire = questionnaire
        self.llm = FakeLLM(*script, model=model)
        self.clock = FakeClock(NOON)
        self.store = store or Store(":memory:")
        self.log = _LogBook()
        self.phones: list[Phone] = []
        self.timers: list[FakeTimers] = []
        self.shown: list[str] = []
        self._with_model, self._expect_errors = with_model, expect_errors

    async def __aenter__(self) -> Server:
        logger = logging.getLogger("ndara")
        self._logger_state = (logger.propagate, logger.level)
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        logger.addHandler(self.log)

        def session(*args: Any, **fields: Any) -> CallSession:
            self.timers.append(FakeTimers(self.clock))
            return CallSession(*args, **fields, timers=self.timers[-1])

        self._patch = mock.patch.object(voice_app, "CallSession", session)
        self._patch.start()
        self.app = voice_app.create_app(self.settings, llm=self.llm if self._with_model else None,
                                        store=self.store, questionnaire=self.questionnaire,
                                        clock=self.clock, now=self.clock)
        self.line = self.app.state.line
        self._life = self.app.router.lifespan_context(self.app)
        await self._life.__aenter__()
        return self

    async def __aexit__(self, kind: Any, error: Any, trace: Any) -> None:
        try:
            for phone in self.phones:
                if kind is None and self.line.registry.get(phone.call_sid) is not None:
                    await phone.hang_up()
            if kind is None:
                self.shown += [json.dumps(self.line.snapshot()), "\n".join(self.log.lines),
                               json.dumps([e.data for e in self.line.bus._events], default=dict)]
                self.shown += [json.dumps([tuple(r) for r in self.store.conn.execute(
                    f"SELECT * FROM {table}")]) for table in ("events", "interviews", "turns")]
        finally:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._life.__aexit__(None, None, None), 10)
            for phone in self.phones:
                if phone.socket is not None:
                    phone.socket.task.cancel()
            self._patch.stop()
            logger = logging.getLogger("ndara")
            logger.removeHandler(self.log)
            logger.propagate, level = self._logger_state
            logger.setLevel(level)
            self.store.close()
        if kind is None:
            problems = [*self.llm.problems, *(p for phone in self.phones if phone.caller
                                              for p in phone.caller.problems)]
            private = {ACCOUNT_SID, AUTH_TOKEN} | {secret for p in self.phones for secret in (
                p.number.lstrip("+"), p.call_sid, p.session_sid, p.token) if len(secret) > 7}
            private -= {"anonymous"}
            problems += [f"shown or written: {secret[:4]}..." for secret in private
                         if any(secret in text for text in self.shown)]
            if not self._expect_errors:
                problems += [line for line in self.log.lines if "unexpected" in line]
                problems += ["a reply of the script was not used"] * len(self.llm.script)
            if problems:
                raise AssertionError("\n".join(problems))

    # -- requests --

    async def ask(self, path: str, method: str = "GET", *, body: bytes = b"",
                  chunked: bool = False, **headers: str) -> Exchange:
        names = {name.replace("_", "-"): value for name, value in headers.items()}
        return await Exchange(self.app, method, path, body=body, headers=names,
                              chunked=chunked).whole()

    async def webhook(self, path: str, form: dict[str, str], *,
                      signature: str | None = None) -> Exchange:
        """A request of Twilio, signed as it signs them."""
        if signature is None:
            signature = sign(PUBLIC_URL + path, form)
        return await self.ask(path, "POST", body=urlencode(form).encode(),
                              Content_Type="application/x-www-form-urlencoded",
                              X_Twilio_Signature=signature)

    async def state(self) -> dict[str, Any]:
        return json.loads((await self.ask("/api/live/state")).body)

    async def owner(self, path: str, method: str = "GET") -> Exchange:
        return await self.ask("/api/owner" + path, method, X_NDARA_Admin_Token=OWNER)

    def sent_to_pages(self, kind: str) -> list[dict[str, Any]]:
        return [dict(event.data) for event in self.line.bus._events if event.type == kind]

    # -- time --

    async def idle(self) -> None:
        """Wait until every call has nothing left to do, or a model stops at a Gate."""
        for phone in self.phones:
            session = self.line.registry.get(phone.call_sid)
            if session is None or phone.socket is None:
                continue
            await asyncio.wait_for(phone.socket.read(), 5)
            settled = asyncio.ensure_future(session.settled())
            stuck = asyncio.ensure_future(self.llm.stuck.wait())
            over = asyncio.ensure_future(session._over.wait())
            done, rest = await asyncio.wait({settled, stuck, over}, timeout=10,
                                            return_when=asyncio.FIRST_COMPLETED)
            for task in rest:
                task.cancel()
            await asyncio.gather(*rest, return_exceptions=True)
            if not done:
                raise AssertionError("a call is stuck")

    async def wait(self, seconds: float) -> None:
        """Let time pass for every call. Their timers ring in order."""
        end = self.clock.now + seconds
        await self.idle()
        while True:
            due = [(*timers.next(), n) for n, timers in enumerate(self.timers) if timers.due]
            if not due or min(due)[0] > end:
                break
            at, name, n = min(due)
            self.clock.now = max(self.clock.now, at)
            self.timers[n].fire(name)
            await self.idle()
        self.clock.now = max(self.clock.now, end)

    def answers(self) -> list[dict[str, Any]]:
        """The answers of each interview in the database, oldest first."""
        return [{step: turn.value_num if turn.code == "__num__"
                 else turn.raw_text if turn.code == "__verbatim__" else turn.code
                 for step, turn in self.line.engine.answers(interview.id).items()}
                for interview in sorted(self.store.interviews(), key=lambda i: i.started_at)]


def tags(twiml: ET.Element) -> list[str]:
    return [element.tag for element in twiml]


# --------------------------------------------------------------------------
# The webhook of a call
# --------------------------------------------------------------------------

class IncomingCall(VoiceTestCase):
    async def test_a_signed_call_gets_a_socket_and_a_token(self):
        async with Server() as server:
            twiml = await Phone(server).dial()
            relay = twiml.find("./Connect/ConversationRelay")
            self.assertEqual((relay.get("url"), relay.get("language")), (SOCKET_URL, "en-US"))
            self.assertIn("supermarket", relay.get("hints"))
            self.assertGreater(len(relay.find("Parameter").get("value")), 40)
            self.assertEqual((await server.state())["limits"]["active"], 1)
            await until(lambda: server.llm.prewarms, "no pre-warm")

            relay = (await Phone(server, FRENCH_CALLER).dial()).find("./Connect/ConversationRelay")
            self.assertEqual(relay.get("language"), "fr-FR")
            self.assertIn("supermarché", relay.get("hints"))

    async def test_who_is_refused(self):
        async with Server() as server:
            form = Phone(server).form
            other = {**form, "AccountSid": "AC" + "0" * 32}
            nameless = {k: v for k, v in form.items() if k != "CallSid"}
            cases = [
                ("no signature", form, "", 403),
                ("a signature for another host", form,
                 sign("https://evil.example.test" + INCOMING, form), 403),
                ("a signature for other fields", form, sign(PUBLIC_URL + INCOMING, other), 403),
                ("another account", other, None, 403),
                ("no call", nameless, None, 400)]
            for name, fields, signature, status in cases:
                with self.subTest(name):
                    answered = await server.webhook(INCOMING, fields, signature=signature)
                    self.assertEqual(answered.status, status)
                    self.assertNotIn("<", answered.text)
            answered = await server.webhook(ENDED, form, signature="wrong")
            self.assertEqual(answered.status, 403)
            self.assertEqual((await server.state())["limits"]["calls_today"], 0)
            self.assertIn("webhook refused: bad signature", server.log.lines)
            self.assertIn("webhook refused: another account", server.log.lines)

    async def test_empty_fields_are_signed_too(self):
        async with Server() as server:                 # Twilio sends some, such as the city
            form = {**Phone(server).form, "CallerCity": "", "CallerZip": ""}
            self.assertEqual((await server.webhook(INCOMING, form)).status, 200)

    async def test_a_query_in_the_address_is_signed_too(self):
        async with Server() as server:
            form = Phone(server).form
            self.assertEqual((await server.webhook(INCOMING + "?a=1", form)).status, 200)
            signature = sign(PUBLIC_URL + INCOMING, form)
            answered = await server.webhook(INCOMING + "?a=1", form, signature=signature)
            self.assertEqual(answered.status, 403)

    async def test_a_body_that_is_too_large(self):
        async with Server() as server:
            for chunked in (False, True):              # the log of the server stays quiet
                answered = await server.ask(INCOMING, "POST", body=b"a=" + b"x" * 70_000,
                                            chunked=chunked)
                self.assertEqual(answered.status, 413)
                self.assertEqual(answered.headers["x-content-type-options"], "nosniff")

    async def test_the_sixth_call_from_one_number(self):
        async with Server() as server:
            for n in range(5):
                self.assertEqual(tags(await Phone(server).dial()), ["Connect"], n)
                await server.line._release(server.phones[-1].call_sid)
            refused = await Phone(server).dial()
            self.assertEqual(refused.find("Reject").get("reason"), "busy")
            self.assertEqual(tags(await Phone(server, "+12025550100").dial()), ["Connect"])

    async def test_the_line_is_closed(self):
        """Nothing is spent to say so when the line is off or when the money is spent."""
        for name, settings, closed in (("the switch", {"enabled": False}, None),
                                       ("the money", {"daily_budget_usd": 0.0}, "budget")):
            with self.subTest(name):
                async with Server(**settings) as server:
                    self.assertEqual(tags(await Phone(server, FRENCH_CALLER).dial()), ["Reject"])
                    self.assertEqual((await server.state())["limits"]["closed"], closed)

    async def test_a_full_day_is_said_three_times_an_hour(self):
        async with Server(calls_per_day=0, with_model=False) as server:
            for n in range(5):
                twiml = await Phone(server, FRENCH_CALLER).dial()
                self.assertEqual(tags(twiml), ["Say", "Hangup"] if n < 3 else ["Reject"], n)
                if n < 3:
                    self.assertIn("fermée", twiml.find("Say").text)
            self.assertEqual((await server.state())["limits"]["closed"], "day_total")
            self.assertAlmostEqual(server.line.gate.spent_today(), 3 * 0.0085)

    async def test_a_call_counts_for_the_day_once_the_caller_agrees(self):
        async with Server() as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            self.assertEqual((await server.state())["limits"]["calls_today"], 0)
            await phone.say("Yes.")
            self.assertEqual((await server.state())["limits"]["calls_today"], 1)
            self.assertEqual(server.sent_to_pages("limits")[-1]["calls_today"], 1)
            await phone.hang_up()
            self.assertEqual((await server.state())["limits"]["calls_today"], 1)

    async def test_twilio_asks_twice_for_the_same_call(self):
        async with Server(max_concurrent=1) as server:
            phone = Phone(server)
            await phone.dial()
            first, taken = phone.token, server.line._taken[phone.call_sid]
            await phone.dial()
            self.assertNotEqual(phone.token, first)
            self.assertIs(server.line._taken[phone.call_sid], taken)
            self.assertEqual((await server.state())["limits"]["active"], 1)
            self.assertEqual(len(server.sent_to_pages("limits")), 1)       # nothing has changed
            self.assertIn("Hello", await phone.connect())

    async def test_the_cache_of_the_model_is_warm_before_the_first_words(self):
        async with Server() as server:
            await until(lambda: len(server.llm.prewarms) == 1, "no pre-warm at the start")
            await Phone(server).dial()
            await until(lambda: len(server.llm.prewarms) == 2, "no pre-warm for the call")
            await until(lambda: not server.line._tasks)
            self.assertEqual(server.llm.requests, [])
        for closed in ({"enabled": False}, {"auth_token": ""}):
            async with Server(**closed) as server:
                await Phone(server).open()
                self.assertEqual(server.llm.prewarms, [])  # nobody can call: it costs nothing

    async def test_a_survey_in_one_language(self):
        survey = food_pulse()
        survey.languages = ["en"]
        async with Server(questionnaire=survey) as server:
            relay = (await Phone(server, FRENCH_CALLER).dial()).find("./Connect/ConversationRelay")
            self.assertEqual(relay.get("language"), "en-US")
        survey.languages = ["es"]
        with self.assertRaisesRegex(ValueError, "English or French"):
            voice_app.create_app(make_settings(), questionnaire=survey)

    async def test_whatever_breaks_the_caller_hears_something(self):
        async with Server(expect_errors=True) as server:
            with mock.patch.object(server.line.gate, "admit", side_effect=OSError("disk: 4155")):
                twiml = await Phone(server).dial()
            self.assertEqual(tags(twiml), ["Say", "Hangup"])
            self.assertIn("technical problem", twiml.find("Say").text)
            line, = (x for x in server.log.lines if "unexpected" in x)
            self.assertIn("OSError", line)
            self.assertNotIn("4155", line)             # the text of an error may quote anything

    async def test_a_variable_is_missing(self):
        async with Server(auth_token="") as server:
            phone = Phone(server)
            for path in (INCOMING, ENDED):
                self.assertEqual((await server.webhook(path, phone.form)).status, 503)
            self.assertEqual((await phone.open()).status, 503)
            self.assertEqual((await server.ask("/live")).status, 200)
            self.assertEqual(json.loads((await server.ask("/health")).body),
                             {"ok": True, "voice": "misconfigured", "active_calls": 0})

    async def test_a_place_without_a_socket_is_given_back(self):
        with mock.patch.object(voice_app, "PLACE_S", -0.95):       # 0.05 s instead of 16
            async with Server(max_concurrent=1) as server:
                await Phone(server).dial()
                self.assertEqual(server.line.gate.view()["active"], 1)
                await until(lambda: server.line.gate.view()["active"] == 0, "the place is kept")
                self.assertEqual(server.line._taken, {})
                self.assertGreater(server.line.gate.spent_today(), 0)

    async def test_a_long_call_keeps_its_place(self):
        async with Server(max_concurrent=1) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await server.line._forget(phone.call_sid)  # done 16 s after the webhook
            self.assertIn(phone.call_sid, server.line._taken)
            self.assertEqual(tags(await Phone(server, "+12025550100").dial()), ["Say", "Hangup"])

    async def test_a_call_that_twilio_could_not_connect(self):
        async with Server(max_concurrent=1) as server:
            twiml = await self.failed(server)
            self.assertEqual(tags(twiml), ["Say", "Hangup"])
            await until(lambda: server.line.gate.view()["active"] == 0, "the place is kept")
            await until(lambda: [x["active"] for x in server.sent_to_pages("limits")] == [1, 0])
            self.assertEqual(tags(await Phone(server).dial()), ["Connect"])

    async def failed(self, server: Server) -> ET.Element:
        phone = Phone(server)
        await phone.dial()
        return await phone.after("failed", ErrorCode="64102")


# --------------------------------------------------------------------------
# The socket
# --------------------------------------------------------------------------

class Handshake(VoiceTestCase):
    async def refused(self, server: Server, phone: Phone, *first: Any) -> int | None:
        socket = await phone.open(*first)
        self.assertEqual(socket.status, 101)
        code = await socket.refused()
        self.assertEqual(server.line.registry.active(), ())
        return code

    async def test_a_bad_signature(self):
        async with Server() as server:
            phone = Phone(server)
            await phone.dial()
            for signature in ("wrong", sign("wss://evil.example.test" + RELAY),
                              sign(SOCKET_URL, token="other")):
                self.assertEqual((await phone.open(signature=signature)).status, 403)
            unsigned = TwilioEnd(server.app, None)
            self.assertEqual(await unsigned.opened(), 403)
            # The token was not used: the real socket still gets in, in either documented form.
            socket = await phone.open(signature=sign(PUBLIC_URL + RELAY))
            self.assertEqual(socket.status, 101)
            await until(lambda: server.line.registry.active(), "the call does not start")
            phone.socket, phone.caller = socket, FakeCaller(socket, server.clock)

    async def test_an_old_token_and_a_wrong_account(self):
        async with Server() as server:
            phone = Phone(server)
            await phone.dial()
            setup = phone.setup(accountSid="AC" + "0" * 32)
            self.assertEqual(await self.refused(server, phone, setup), 1008)
            server.clock.advance(60)
            self.assertEqual(await self.refused(server, phone), 1008)
            self.assertIn("socket refused: another account", server.log.lines)
            self.assertIn("socket refused: unknown, used or expired token", server.log.lines)

    async def test_a_token_works_once_and_for_its_call(self):
        async with Server() as server:
            phone, other = Phone(server), Phone(server, "+12025550100")
            await phone.dial()
            await other.dial()
            await phone.connect()
            for first in (phone.setup(), other.setup(customParameters={"token": phone.token}),
                          other.setup(customParameters={})):
                socket = await phone.open(first)
                self.assertEqual(await socket.refused(), 1008)
            self.assertEqual(len(server.line.registry.active()), 1)
            self.assertIn("Hello", await other.connect())  # its own token still works

    async def test_the_first_message(self):
        async with Server() as server:
            phone = Phone(server)
            await phone.dial()
            for first in ({"type": "prompt", "voicePrompt": "Hello", "last": True}, "not JSON",
                          {"type": "setup"}, phone.setup(connectionType="reconnect")):
                with self.subTest(str(first)[:30]):
                    self.assertEqual(await self.refused(server, phone, first), 1008)
            with mock.patch.object(voice_app, "SETUP_S", 0.02):
                silent = TwilioEnd(server.app, sign(SOCKET_URL))
                await silent.opened()
                self.assertEqual(await silent.refused(), 1008)

    async def test_an_error_while_a_call_connects(self):
        async with Server(expect_errors=True) as server:
            phone = Phone(server)
            await phone.dial()
            with mock.patch.object(server.line.tokens, "redeem", side_effect=KeyError("4155")):
                self.assertEqual(await self.refused(server, phone), 1008)
            line, = (x for x in server.log.lines if "unexpected" in x)
            self.assertIn("socket refused: unexpected KeyError", line)
            self.assertNotIn("4155", line)

    async def test_a_socket_that_comes_too_late(self):
        async with Server(max_concurrent=1) as server:
            phone, other = Phone(server), Phone(server, "+12025550100")
            await phone.dial()
            self.assertEqual(tags(await other.dial()), ["Say", "Hangup"])
            server.clock.advance(20)
            self.assertEqual(tags(await other.dial()), ["Connect"])
            self.assertEqual(await self.refused(server, phone), 1008)   # the place is taken
            self.assertIn("Hello", await other.connect())


class Calls(VoiceTestCase):
    @mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0)
    async def test_a_whole_call(self):
        async with Server(*script_of(FULL_CALL)) as server:
            phone = Phone(server)
            await phone.dial()
            self.assertIn("I'm an A.I. interviewer", await phone.connect())
            await phone.say("Yes.")
            for words, _ in FULL_CALL:
                await phone.say(words)
            await phone.say("No, that's all.")
            await server.wait(30)
            self.assertEqual(phone.caller.goodbye, {"reason": "completed"})
            self.assertEqual(tags(await phone.after(HandoffData='{"reason": "completed"}')),
                             ["Hangup"])
            await until(lambda: not server.line.registry.active(), "the call is not over")
            self.assertEqual(server.answers(), [FULL_ANSWERS])
            self.assertFalse(any("failed" in line for line in server.log.lines))

            await until(lambda: server.line.results["steps"]["hardest_food"]["n"] == 1,
                        "the results do not follow")
            state = await server.state()
            call, = state["calls"]
            self.assertEqual((call["phase"], call["ended"]["disposition"]), ("closed", "complete"))
            self.assertEqual([a["step_id"] for a in call["answers"]], [s.id for s in Q.steps])
            self.assertEqual(state["results"]["steps"]["main_shop"]["counts"]["supermarket"], 1)
            self.assertEqual(state["latency"]["llm"]["n"], 8)
            await until(lambda: server.line.gate.view()["active"] == 0, "its place is kept")
            await until(lambda: len(server.store.events_since("1970", ["voice_call_over"])) == 1)
            # Whole minutes of phone, eight requests, the pre-warms of the start and of the call.
            minutes = -(-call["ended"]["duration_s"] // 60)
            self.assertAlmostEqual(server.line.gate.spent_today(), minutes * 0.0785
                                   + 8 * (60 * 4 + 40 * 20 + 3000 * 0.2 + 50 * 5) / 1e6
                                   + 2 * (2 * 4 + 4000 * 5) / 1e6)
            await until(lambda: len(server.store.events_since("1970", ["voice_latency"])) == 10,
                        "the response times are not kept")
            line = server.store.events_since("1970", ["voice_latency"])[1]
            self.assertEqual((line["payload"]["path"], line["payload"]["step_id"]),
                             ("llm", "household_size"))
            self.assertEqual(line["interview_id"], server.store.interviews()[0].id)

    async def test_two_calls_at_once_and_a_fourth_caller(self):
        async with Server(model=OfflineModel(Q)) as server:
            english, french = Phone(server), Phone(server, FRENCH_CALLER)
            for phone in (english, french):
                await phone.dial()
            self.assertIn("I'm an A.I. interviewer", await english.connect())
            self.assertIn("intelligence artificielle", await french.connect())
            third, fourth = Phone(server, "+12025550101"), Phone(server, "+12025550102")
            await third.dial()
            twiml = await fourth.dial()
            self.assertEqual(tags(twiml), ["Say", "Hangup"])
            self.assertIn("busy", twiml.find("Say").text)

            await english.say("Yes.")
            await french.say("Oui.")
            for one, two in (("Four.", "Six."), ("The supermarket.", "Au marché."),
                             ("Ninety dollars.", "Cinquante dollars.")):
                await english.say(one)
                await french.say(two)
            self.assertEqual(server.answers(), [
                {"household_size": 4, "main_shop": "supermarket", "food_spend_week": 90},
                {"household_size": 6, "main_shop": "market", "food_spend_week": 50}])
            first, second = server.store.interviews()
            self.assertNotEqual(first.respondent_hash, second.respondent_hash)
            state = await server.state()
            self.assertEqual([c["language"] for c in state["calls"]], ["fr", "en"])
            for call, words in zip(state["calls"], ("Six.", "Four.")):
                said = [x["text"] for x in call["transcript"] if x["who"] == "caller"]
                self.assertIn(words, said)
                self.assertEqual(len(said), 4)

    async def test_a_hang_up(self):
        async with Server(answer("household_size", 4, "four"), [Gate()]) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            await phone.say("Four.")
            await phone.say("Supermarket.")            # the model is still thinking
            self.assertEqual(tags(await phone.after()), ["Hangup"])
            await until(lambda: not server.line.registry.active(), "the call goes on")
            self.assertEqual(server.llm.dropped, 1)
            call, = (await server.state())["calls"]
            self.assertEqual((call["ended"]["reason"], call["ended"]["answered"]), ("hangup", 1))

    async def test_a_lost_socket_that_comes_back(self):
        async with Server(model=OfflineModel(Q)) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            await phone.say("Four.")
            phone.socket.lose(1005)                    # what uvicorn says of a cut connection
            await until(lambda: phone.socket.task.done(), "the old socket is kept")
            stranger = Phone(server, "+12025550100")   # knows the call, not its session
            socket = await stranger.open(phone.setup(connectionType="reconnect",
                                                     sessionId="VX" + "0" * 32))
            self.assertEqual(await socket.refused(), 1008)
            await phone.reconnect()
            await server.wait(3)
            self.assertIn(Q.step("main_shop").prompt("en"), phone.caller.cycles[-1].text)
            await phone.say("The supermarket.")
            self.assertEqual(server.answers(), [{"household_size": 4,
                                                 "main_shop": "supermarket"}])

    async def test_a_new_socket_before_the_old_one_looks_lost(self):
        async with Server(model=OfflineModel(Q)) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            old = phone.socket
            await phone.reconnect()
            await until(lambda: old.task.done(), "the old socket is kept")
            await server.wait(3)
            await phone.say("Four.")
            self.assertEqual(server.answers(), [{"household_size": 4}])

    async def test_twilio_reports_a_failure(self):
        async with Server(model=OfflineModel(Q)) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            twiml = await phone.after("failed", ErrorCode="64105")
            self.assertEqual(tags(twiml), ["Say", "Hangup"])
            self.assertIn("technical problem", twiml.find("Say").text)
            await until(lambda: not server.line.registry.active(), "the call goes on")
            self.assertEqual((await server.state())["calls"][0]["ended"]["reason"], "error")
            self.assertTrue(any("64105" in line for line in server.log.lines))

    async def test_no_apology_after_a_goodbye(self):
        async with Server() as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("No.")
            await server.wait(30)
            await until(lambda: not server.line.registry.active(), "the call goes on")
            self.assertEqual(tags(await phone.after("failed", ErrorCode="64105")), ["Hangup"])

    async def test_the_end_of_a_call_without_its_webhook(self):
        async with Server(max_concurrent=1) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            with mock.patch.object(voice_app, "PLACE_S", -0.95):   # 0.05 s instead of 16
                await phone.say("No.")
                await server.wait(30)
                await until(lambda: server.line.gate.view()["active"] == 0, "the place is kept")
                await until(lambda: not server.line._taken, "the call is remembered for ever")

    async def test_after_a_restart_twilio_still_gets_an_answer(self):
        async with Server() as server:
            twiml = await Phone(server, FRENCH_CALLER).after("failed", ErrorCode="nonsense 4155")
            self.assertEqual(twiml.find("Say").get("language"), "fr-FR")
            self.assertFalse(any("4155" in line for line in server.log.lines))

    async def test_the_language_of_the_apology_follows_the_call(self):
        async with Server(tool("switch_language", language="fr"), expect_errors=True) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            await phone.say("Could we do this in French?")
            twiml = await phone.after("failed")
            self.assertEqual(twiml.find("Say").get("language"), "fr-FR")

    async def test_without_a_model_the_page_says_so(self):
        async with Server(with_model=False) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            await phone.say("Four.")
            state = await server.state()
            self.assertEqual((state["server"]["model"], state["calls"][0]["mode"]), (None, "rules"))
            self.assertEqual(server.answers(), [{"household_size": 4}])

    async def test_the_server_stops_during_a_call(self):
        async with Server(model=OfflineModel(Q)) as server:
            phone, late = Phone(server), Phone(server, "+12025550100")
            await phone.dial()
            await late.dial()
            await phone.connect()
            await phone.say("Yes.")
            await phone.listen()
            closing = asyncio.create_task(server.line.close_calls())
            await until(lambda: "system is restarting" in phone.caller.cycles[-1].text,
                        "no apology on the open call")
            socket = await late.open()
            self.assertEqual(await socket.refused(), 1008)
            self.assertIn("socket refused: the server is stopping", server.log.lines)
            twiml = await Phone(server, "+12025550101").dial()
            self.assertIn("busy", twiml.find("Say").text)
            await server.wait(30)
            await asyncio.wait_for(closing, 5)
            self.assertEqual(phone.caller.goodbye, {"reason": "restart"})
            self.assertEqual((await server.state())["calls"][0]["ended"]["reason"], "restart")

    async def test_interviews_that_an_earlier_process_left_open(self):
        store = Store(":memory:")
        engine = InterviewEngine(store, Q, coder=RulesCoder(), offer_corpus=False)
        lost = engine.start(respondent_hash="r_one", language="en", channel=Channel.PHONE.value,
                            stratum=STRATUM).interview_id
        async with Server(store=store) as server:
            self.assertNotEqual(server.store.get_interview(lost).disposition, "in_progress")

    async def test_the_server_closes_what_it_has_opened(self):
        class Client(FakeLLM):
            closed = False

            async def close(self) -> None:
                self.closed = True

        client = Client()
        with tempfile.TemporaryDirectory() as folder:
            settings = make_settings(db_path=str(Path(folder) / "voice.db"))
            app = voice_app.create_app(settings, llm=client)
            async with app.router.lifespan_context(app):
                self.assertEqual(app.state.line.store.interviews(), [])
                self.assertFalse(client.closed)
            self.assertTrue(client.closed)
            with self.assertRaises(sqlite3.ProgrammingError):
                app.state.line.store.interviews()

    async def test_a_server_that_only_shuts_down_apologizes_too(self):
        async with Server(model=OfflineModel(Q)) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            closing = asyncio.create_task(server.line.shut_down())
            await until(lambda: "system is restarting" in phone.caller.cycles[-1].text)
            await server.wait(30)
            await asyncio.wait_for(closing, 5)
            self.assertEqual(server.line.registry.active(), ())

    async def test_the_last_writes_finish_before_the_server_stops(self):
        written: list[bool] = []

        async def write() -> None:
            await asyncio.sleep(0.05)
            written.append(True)

        async with Server() as server:
            server.line._spawn(write())
            await server.line.shut_down()
            self.assertEqual(written, [True])
            with mock.patch.object(voice_app, "LAST_WRITES_S", 0.02):
                endless = server.line._spawn(asyncio.sleep(3600))
                await asyncio.wait_for(server.line.shut_down(), 5)     # but it does stop
            self.assertTrue(endless.cancelled())

    async def test_what_breaks_in_the_background_is_logged_without_its_text(self):
        async def fail() -> None:
            raise OSError("disk: 4155")

        async with Server(expect_errors=True) as server:
            await server.line._spawn(fail())
            line, = (x for x in server.log.lines if "unexpected" in x)
            self.assertIn("in the background: unexpected OSError at test_voice_app.py", line)
            self.assertNotIn("4155", line)


class Frames(VoiceTestCase):
    async def test_what_is_too_large_or_not_text_is_ignored(self):
        async with Server(model=OfflineModel(Q)) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.listen()
            phone.socket.put(b"\x00\x01")
            phone.socket.put({"type": "prompt", "voicePrompt": "no " * 9000, "last": True})
            await phone.say("Yes.")
            self.assertIn("frame ignored: binary", server.log.lines)
            self.assertIn("frame ignored: too large", server.log.lines)
            self.assertTrue((await server.state())["calls"][0]["consent"]["granted"])

    async def test_too_many_frames_are_read_slowly(self):
        class Flood:
            async def receive(self) -> dict[str, Any]:
                return {"type": "websocket.receive", "text": "{}"}

        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        socket = voice_app.TwilioSocket(Flood())
        with mock.patch.object(voice_app.asyncio, "sleep", sleep):
            for _ in range(voice_app.MAX_FRAMES_PER_S):
                await socket.receive()
            self.assertEqual(slept, [])
            await socket.receive()
        self.assertEqual(len(slept), 1)
        self.assertTrue(0.5 < slept[0] <= 1.0, slept)

        now = 100.0
        socket = voice_app.TwilioSocket(Flood())
        with mock.patch.object(voice_app.asyncio, "sleep", sleep), mock.patch.object(
                voice_app.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: now)):
            for second in (100.0, 101.0):              # a new second, a new allowance
                now, slept = second, []
                for _ in range(voice_app.MAX_FRAMES_PER_S):
                    await socket.receive()
                self.assertEqual(slept, [])

    async def test_how_a_connection_ended(self):
        for code, seen in ((1000, 1000), (1011, 1011), (1005, 1006), (None, 1006)):
            class Gone:
                async def receive(self) -> dict[str, Any]:
                    return {"type": "websocket.disconnect", "code": code}

            with self.subTest(code), self.assertRaises(voice_app.RelayClosed) as caught:
                await voice_app.TwilioSocket(Gone()).receive()
            self.assertEqual(caught.exception.code, seen)

    async def test_a_socket_never_fails_otherwise_than_closed(self):
        class Broken:
            async def receive(self) -> Any:
                raise RuntimeError("some error of the server")

            send_text = close = receive

        for work in (lambda s: s.receive(), lambda s: s.send({"type": "end"})):
            socket = voice_app.TwilioSocket(Broken())
            with self.assertRaises(voice_app.RelayClosed) as caught:
                await work(socket)
            self.assertEqual(caught.exception.code, 1006)
            await asyncio.wait_for(socket.over(), 1)
            await socket.close()


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------

class Page(VoiceTestCase):
    async def test_files(self):
        async with Server() as server:
            for path, kind in (("/", "text/html"), ("/live", "text/html"),
                               ("/static/live.js", "text/javascript"),
                               ("/static/live.css", "text/css"),
                               ("/static/style.css", "text/css")):
                with self.subTest(path):
                    answered = await server.ask(path)
                    self.assertEqual(answered.status, 200)
                    self.assertTrue(answered.headers["content-type"].startswith(kind))
                    self.assertIn("script-src 'self'", answered.headers["content-security-policy"])
                    self.assertEqual(answered.headers["x-content-type-options"], "nosniff")

    async def test_nothing_else_exists(self):
        async with Server() as server:
            for method, path in (
                    ("GET", "/nothing"), ("GET", "/live/"), ("GET", INCOMING), ("GET", ENDED),
                    ("GET", RELAY), ("POST", "/"), ("DELETE", "/api/live/state"),
                    ("GET", "/static/app.js"), ("GET", "/static/live.html"),
                    ("GET", "/static/../../.env"), ("GET", "/static/..%2f..%2f.env"),
                    ("GET", "/static/"), ("GET", "/.env"), ("GET", "/data/voice.db"),
                    ("GET", "/api/interviews"), ("GET", "/docs"), ("GET", "/api/live")):
                with self.subTest(f"{method} {path}"):
                    answered = await server.ask(path, method)
                    self.assertEqual((answered.status, answered.text), (404, "Not Found"))
                    self.assertIn("content-security-policy", answered.headers)

    async def test_a_page_that_is_not_installed(self):
        async with Server() as server:
            with mock.patch.object(voice_app, "PAGE", "missing.html"):
                self.assertEqual((await server.ask("/")).status, 404)

    async def test_a_request_that_is_never_finished(self):
        async with Server() as server:
            request = Exchange(server.app, "POST", INCOMING, chunked=True)
            request._to_app.get_nowait()
            request.leave()
            await request.whole()
            self.assertEqual((request.status, request.body), (0, b""))

    async def test_the_state_before_any_call(self):
        async with Server(phone_display="+1 202 555 0199", contact="owner@example.test") as server:
            state = await server.state()
            self.assertEqual(set(state), {"v", "seq", "server", "questionnaire", "calls",
                                          "latency", "limits", "results"})
            self.assertEqual(state["server"], {"status": "ready", "model": "claude-opus-5-6",
                                               "phone_display": "+1 202 555 0199",
                                               "contact": "owner@example.test"})
            self.assertEqual([s["step_id"] for s in state["questionnaire"]["steps"]],
                             [s.id for s in Q.steps])
            self.assertEqual((state["calls"], state["results"]["calls"]), ([], 0))
            self.assertEqual(json.loads((await server.ask("/health")).body),
                             {"ok": True, "voice": "ready", "active_calls": 0})

    async def test_an_error_shows_nothing(self):
        async with Server(expect_errors=True) as server:
            with mock.patch.object(server.line, "snapshot", side_effect=KeyError("+12025550123")):
                answered = await server.ask("/api/live/state")
            self.assertEqual((answered.status, answered.text), (500, "Internal Server Error"))
            self.assertIn("content-security-policy", answered.headers)
            line, = (x for x in server.log.lines if "unexpected" in x)
            self.assertIn("KeyError", line)

    async def test_the_results_are_read_once_for_many_changes(self):
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.2):
            async with Server() as server:
                line, began = server.line, []
                read = line._read_results
                line._read_results = lambda: began.append(line._results_at) or read()
                for size in (1, 2):
                    for _ in range(5):
                        line._results_changed()
                    await until(lambda: len(server.sent_to_pages("results")) == size)
                self.assertEqual(len(began), 2)
                self.assertGreater(began[1] - began[0], 0.15)

    async def test_a_reading_that_began_before_a_deletion_is_not_shown(self):
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0):
            async with Server() as server:
                line, reading, go_on = server.line, threading.Event(), threading.Event()
                fresh = line._read_results()
                quoted = {**fresh, "steps": {**fresh["steps"], "hardest_food": {
                    **fresh["steps"]["hardest_food"], "recent": ["Beef, it has doubled."]}}}

                def old() -> dict[str, Any]:
                    line._read_results = lambda: fresh
                    reading.set()
                    go_on.wait(5)
                    return quoted

                line.results, line._read_results = quoted, old
                line._results_changed()
                await until(reading.is_set)
                line._results_changed(erased=True)
                shown = (await server.ask("/api/live/state")).text     # already now
                self.assertNotIn("Beef", shown)
                self.assertIn("hardest_food", shown)
                go_on.set()
                await until(lambda: server.sent_to_pages("results"))
                self.assertEqual(server.sent_to_pages("results"), [fresh])
                self.assertIs(line.results, fresh)

    async def test_deleted_answers_leave_the_page(self):
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0):
            async with Server(*script_of(FULL_CALL)) as server:
                phone = Phone(server)
                await phone.dial()
                await phone.connect()
                await phone.say("Yes.")
                for words, _ in FULL_CALL:
                    await phone.say(words)
                await until(lambda: server.line.results["steps"]["hardest_food"]["n"] == 1,
                            "the results do not follow")
                self.assertIn("Beef", (await server.ask("/api/live/state")).text)
                server.line._results_planned = True    # the next reading is not for now
                await phone.say("Delete my answers, please.")
                self.assertNotIn("Beef", (await server.ask("/api/live/state")).text)
                server.line._results_planned = False
                await server.wait(30)
                await until(lambda: server.line.results["calls"] == 0, "still in the results")
                self.assertNotIn("Beef", (await server.ask("/api/live/state")).text)
                self.assertNotIn("Beef", json.dumps([dict(e.data)
                                                     for e in server.line.bus._events]))
                self.assertEqual((await server.state())["calls"], [])

    async def test_a_phone_number_inside_an_answer_is_nowhere(self):
        """Said in words, it used to be hidden in the events, and shown in the snapshot."""
        said = "Beef. Call me at four one five, five five five, two six seven one."
        script = [*FULL_CALL[:-1], (said, answer("hardest_food", "Beef", "Beef"))]
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0):
            async with Server(*script_of(script), admin_token=OWNER) as server:
                phone = Phone(server)
                await phone.dial()
                await phone.connect()
                await phone.say("Yes.")
                for words, _ in script:
                    await phone.say(words)
                await phone.hang_up()
                ref = (await server.state())["calls"][0]["call"]
                self.assertEqual((await server.owner(f"/calls/{ref}/show", "POST")).status, 200)
                await until(lambda: server.line.results["steps"]["hardest_food"]["recent"])
                shown = (await server.ask("/api/live/state")).text
                self.assertIn("Call me at [TEL]", shown)
                stored = json.dumps([tuple(r) for r in server.store.conn.execute(
                    "SELECT * FROM turns")])
                for text in (shown, stored, json.dumps(server.sent_to_pages("results"))):
                    self.assertNotIn("four one", text)
                    self.assertNotIn("six seven", text)

    async def test_many_visitors_share_one_snapshot(self):
        async with Server() as server:
            with mock.patch.object(server.line, "snapshot", wraps=server.line.snapshot) as made:
                for _ in range(10):
                    first = (await server.ask("/api/live/state")).body
                self.assertEqual(made.call_count, 1)
                server.line.bus.publish("limits", {"active": 1})
                self.assertNotEqual((await server.ask("/api/live/state")).body, first)
                self.assertEqual(made.call_count, 2)

    async def test_private_words(self):
        async with Server(*script_of(FULL_CALL), public_words=False) as server:
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            for words, _ in FULL_CALL:
                await phone.say(words)
            shown = (await server.ask("/api/live/state")).text
            self.assertIn("meat_fish", shown)
            for words in ("Beef", "four of us", "bucks"):
                self.assertNotIn(words, shown)


class Owner(VoiceTestCase):
    """Once a caller has hung up, only the owner of the line can take the call off the page."""

    async def a_call(self, server: Server) -> str:
        phone = Phone(server)
        await phone.dial()
        await phone.connect()
        await phone.say("Yes.")
        for words, _ in FULL_CALL:
            await phone.say(words)
        await server.wait(30)
        await phone.hang_up()
        return (await server.state())["calls"][0]["call"]

    def food(self, server: Server) -> dict[str, Any]:
        return server.line.results["steps"]["hardest_food"]

    async def test_words_wait_until_they_have_been_read(self):
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0):
            async with Server(*script_of(FULL_CALL), admin_token=OWNER) as server:
                ref = await self.a_call(server)
                await until(lambda: self.food(server)["n"] == 1)
                self.assertEqual((self.food(server)["recent"], self.food(server)["waiting"]),
                                 ([], 1))
                waiting, = json.loads((await server.owner("/words")).body)["waiting"]
                self.assertEqual((waiting["call"], waiting["step_id"]), (ref, "hardest_food"))
                self.assertIn("Beef", waiting["words"])
                self.assertEqual((await server.owner(f"/calls/{ref}/show", "POST")).status, 200)
                await until(lambda: self.food(server)["recent"])
                self.assertEqual(self.food(server)["waiting"], 0)
                self.assertEqual(json.loads((await server.owner("/words")).body), {"waiting": []})

    async def test_a_call_that_is_over_leaves_the_page(self):
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0):
            async with Server(*script_of(FULL_CALL), admin_token=OWNER) as server:
                ref = await self.a_call(server)
                self.assertIn("Beef", (await server.ask("/api/live/state")).text)
                erased = await server.owner(f"/calls/{ref}/erase", "POST")
                self.assertEqual((erased.status, json.loads(erased.body)),
                                 (200, {"call": ref, "erased": True, "off_the_page": True}))
                state = await server.state()
                self.assertEqual(state["calls"], [])
                self.assertNotIn("Beef", json.dumps(state))
                await until(lambda: server.line.results["calls"] == 0)
                self.assertNotIn("Beef", json.dumps([tuple(r) for r in server.store.conn.execute(
                    "SELECT * FROM turns")]))
                self.assertEqual((await server.owner(f"/calls/{ref}/show", "POST")).status, 404)
                self.assertEqual((await server.owner(f"/calls/{ref}/erase", "POST")).status, 200)

    async def test_a_call_in_progress_leaves_the_page_at_once(self):
        with mock.patch.object(voice_app, "RESULTS_EVERY_S", 0.0):
            async with Server(*script_of(FULL_CALL), admin_token=OWNER) as server:
                phone = Phone(server)
                await phone.dial()
                await phone.connect()
                await phone.say("Yes.")
                await phone.say(FULL_CALL[0][0])
                ref = (await server.state())["calls"][0]["call"]
                self.assertEqual((await server.owner(f"/calls/{ref}/show", "POST")).status, 409)
                erased = await server.owner(f"/calls/{ref}/erase", "POST")
                self.assertEqual((erased.status, json.loads(erased.body)["erased"]), (202, False))
                self.assertEqual((await server.state())["calls"], [])
                for words, _ in FULL_CALL[1:]:                   # the caller goes on, unseen
                    await phone.say(words)
                self.assertEqual((await server.state())["calls"], [])
                self.assertNotIn("Beef", json.dumps([dict(e.data)
                                                     for e in server.line.bus._events]))
                await phone.hang_up()
                await until(lambda: server.line.results["calls"] == 0, "it is still counted")
                interview, = server.store.interviews()
                self.assertEqual(interview.consent_survey, "withdrawn")

    async def test_nobody_else(self):
        for token, status in ((OWNER, 401), ("", 403)):
            async with Server(admin_token=token) as server:
                for method, path in (("GET", "/words"), ("POST", "/calls/c_2222abcd/show"),
                                     ("POST", "/calls/c_2222abcd/erase")):
                    for given in ({}, {"X_NDARA_Admin_Token": ""},
                                  {"X_NDARA_Admin_Token": "a-long-test-token-0002"}):
                        with self.subTest(path, given=given, token=token):
                            answered = await server.ask("/api/owner" + path, method, **given)
                            self.assertEqual(answered.status, status)
                    in_the_address = await server.ask(
                        f"/api/owner{path}?token={token}&x-ndara-admin-token={token}", method)
                    self.assertEqual(in_the_address.status, status)
                self.assertNotIn(OWNER, "\n".join(server.log.lines))

    async def test_unknown_calls_and_other_methods(self):
        async with Server(admin_token=OWNER) as server:
            for method, path in (("POST", "/calls/c_2222abcd/show"),
                                 ("POST", "/calls/c_2222abcd/erase"),
                                 ("GET", "/calls/c_2222abcd/erase"), ("POST", "/words")):
                with self.subTest(f"{method} {path}"):
                    self.assertEqual((await server.owner(path, method)).status, 404)


class Stream(VoiceTestCase):
    @staticmethod
    def parse(frame: str) -> dict[str, Any]:
        lines = dict(line.split(": ", 1) for line in frame.strip().splitlines())
        event = json.loads(lines["data"])
        assert lines["id"] == str(event["seq"]) and lines["event"] == event["type"]
        return event

    async def test_a_browser_follows_a_call(self):
        async with Server(answer("household_size", 4, "four")) as server:
            since = (await server.state())["seq"]
            browser = Exchange(server.app, "GET", f"/api/live/stream?since={since}")
            self.assertEqual(await browser.read(), ": connected\n\n")
            self.assertEqual((browser.status, browser.headers["content-type"],
                              browser.headers["x-accel-buffering"]),
                             (200, "text/event-stream; charset=utf-8", "no"))
            phone = Phone(server)
            await phone.dial()
            await phone.connect()
            await phone.say("Yes.")
            await phone.say("Four.")
            events = []
            while not events or events[-1]["type"] != "answer.recorded":
                events.append(self.parse(await browser.read()))
            self.assertEqual(events[0]["type"], "limits")
            self.assertEqual(events[1]["type"], "call.started")
            self.assertEqual([e["seq"] for e in events], sorted({e["seq"] for e in events}))
            self.assertRegex(events[-1]["call"], r"\Ac_\w{8}\Z")

            # After a cut, the browser gives the last number it saw: it misses nothing.
            again = Exchange(server.app, "GET", f"/api/live/stream?since={since}",
                             headers={"Last-Event-ID": str(events[-2]["seq"])})
            await again.read()
            self.assertEqual(self.parse(await again.read()), events[-1])
            unknown = Exchange(server.app, "GET", "/api/live/stream?since=12")
            await unknown.read()
            self.assertEqual(self.parse(await unknown.read())["type"], "resync")

            for one in (browser, again, unknown):
                self.assertFalse(one.over)
                one.leave()
                await asyncio.wait_for(one.task, 5)
            self.assertEqual((server.line.bus._readers, server.line._streams), ({}, set()))

    async def test_a_strange_position_means_from_now_on(self):
        async with Server() as server:
            server.line.bus.publish("limits", {"active": 1})
            for since in ("abc", "-1", "²", "9" * 30, ""):
                with self.subTest(since):
                    browser = Exchange(server.app, "GET", "/api/live/stream",
                                       headers={"Last-Event-ID": since} if since.isascii() else {})
                    await browser.read()
                    server.line.bus.publish("limits", {"active": 2})
                    self.assertEqual(self.parse(await browser.read())["data"], {"active": 2})
                    browser.leave()
                    await asyncio.wait_for(browser.task, 5)

    async def test_a_quiet_stream_stays_open(self):
        with mock.patch.object(voice_app, "HEARTBEAT_S", 0.01):
            async with Server() as server:
                browser = Exchange(server.app, "GET", "/api/live/stream")
                await browser.read()
                self.assertEqual([await browser.read() for _ in range(2)],
                                 [": still here\n\n"] * 2)
                server.line.bus.publish("limits", {"active": 2})
                while (frame := await browser.read()).startswith(":"):
                    pass
                self.assertEqual(self.parse(frame)["data"], {"active": 2})
                browser.leave()

    async def test_a_stream_that_breaks_is_not_answered_twice(self):
        async with Server(expect_errors=True) as server:
            with mock.patch.object(voice_app, "sse_frame", side_effect=KeyError("4155")):
                browser = Exchange(server.app, "GET", "/api/live/stream")
                await browser.read()
                server.line.bus.publish("limits", {"active": 2})
                await browser.whole()
            self.assertEqual((browser.status, browser.body), (200, b""))
            line, = (x for x in server.log.lines if "unexpected" in x)
            self.assertIn("while answering: unexpected KeyError", line)
            self.assertNotIn("4155", line)
            self.assertEqual(server.line.bus._readers, {})

    async def test_the_place_is_limited(self):
        async with Server() as server:
            server.line.bus._max_readers = 1
            browser = Exchange(server.app, "GET", "/api/live/stream")
            await browser.read()
            refused = await server.ask("/api/live/stream")
            self.assertEqual((refused.status, refused.headers["retry-after"]), (503, "30"))
            browser.leave()
            await asyncio.wait_for(browser.task, 5)
            self.assertEqual((await server.ask("/api/live/stream", "HEAD")).status, 200)

    async def test_one_visitor_cannot_take_every_place(self):
        """The address comes from our proxy. What the visitor writes on its left is ignored."""
        async with Server() as server:
            server.line.bus._max_readers = 5

            async def open_page(address: str) -> Exchange:
                page = Exchange(server.app, "GET", "/api/live/stream",
                                headers={"X-Forwarded-For": address})
                await page.read()
                return page

            greedy = [await open_page(f"9.9.9.{n}, 1.1.1.1") for n in range(5)]
            again = await server.ask("/api/live/stream", X_Forwarded_For="9.9.9.9, 1.1.1.1")
            self.assertEqual(again.status, 503)
            judges = [await open_page(address) for address in ("8.8.8.8", "8.8.4.4")]
            for page in greedy[:2]:                              # the oldest ones end properly
                await asyncio.wait_for(page.whole(), 5)
                self.assertTrue(page.over)
            self.assertFalse(any(page.over for page in (*greedy[2:], *judges)))
            # Three streams each is fair: then the page is full for everyone.
            full = await server.ask("/api/live/stream", X_Forwarded_For="8.8.1.1")
            self.assertEqual(full.status, 503)
            server.line.bus.publish("limits", {"active": 2})
            self.assertEqual(self.parse(await judges[0].read())["data"], {"active": 2})
            for page in (*greedy[2:], *judges):
                page.leave()

    async def test_the_server_can_stop_with_pages_open(self):
        async with Server() as server:
            browser = Exchange(server.app, "GET", "/api/live/stream")
            await browser.read()
            await asyncio.wait_for(server.line.close_calls(), 5)
            await asyncio.wait_for(browser.task, 5)
            self.assertTrue(browser.over)


# --------------------------------------------------------------------------
# The start
# --------------------------------------------------------------------------

class Start(unittest.TestCase):
    """`python -m ndara.voice`, up to the moment when a port would be opened."""

    def setUp(self):
        self.port_is_free = True
        self.created: list[Any] = []
        self.ran = 0

        def run(server: Any) -> None:
            self.server, server.started = server, self.port_is_free
            self.ran += 1

        for target in (mock.patch.object(entry.logging, "basicConfig"),
                       mock.patch.object(entry._Server, "run", run),
                       mock.patch.object(entry, "create_app", self.create)):
            target.start()
            self.addCleanup(target.stop)
        levels = {name: logging.getLogger(name).level for name in entry.QUIET}
        self.addCleanup(lambda: [logging.getLogger(n).setLevel(v) for n, v in levels.items()])

    def create(self, settings: Any, **fields: Any) -> Any:
        self.created.append((settings, fields))
        return mock.Mock()

    def start(self, **env: str) -> tuple[int, str]:
        base = {name: value for name, value in os.environ.items()
                if name.upper() in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "HOME", "USERPROFILE")}
        with mock.patch.dict(os.environ, {**base, **env}, clear=True), \
                self.assertLogs("ndara.voice", "INFO") as log:
            code = entry.main()
        return code, "\n".join(log.output)

    def test_a_bad_variable(self):
        code, log = self.start(PORT="s3cret")
        self.assertEqual((code, self.ran), (2, 0))
        self.assertIn("PORT", log)
        self.assertNotIn("s3cret", log)

    def test_without_the_variables_of_twilio_only_the_page_works(self):
        code, log = self.start(ANTHROPIC_API_KEY="test-key")
        self.assertEqual(self.ran, 1)
        for name in ("NDARA_PUBLIC_URL", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"):
            self.assertRegex(log, rf"ERROR.*{name}")
        self.assertIsNone(self.created[0][1]["llm"])
        self.assertNotIn("takes calls", log)
        self.assertEqual(code, 0)

    def test_a_package_is_missing(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            code, log = self.start(NDARA_PUBLIC_URL=PUBLIC_URL, TWILIO_ACCOUNT_SID=ACCOUNT_SID,
                                   TWILIO_AUTH_TOKEN=AUTH_TOKEN, ANTHROPIC_API_KEY="test-key",
                                   NDARA_SALT="test-salt")
        self.assertEqual((code, self.ran), (2, 0))
        self.assertIn("the package anthropic is missing: pip install -r requirements-voice.txt",
                      log)
        with mock.patch.dict(sys.modules, {"uvicorn": None}), \
                self.assertRaisesRegex(SystemExit, "needs the package uvicorn: pip install"):
            del sys.modules["ndara.voice.__main__"]    # the patch puts it back
            runpy.run_module("ndara.voice")

    def test_a_port_that_is_taken(self):
        self.port_is_free = False
        self.assertEqual(self.start()[0], 1)

    def test_how_the_server_runs(self):
        self.start(PORT="8080", HOST="127.0.0.1")
        config = self.server.config
        self.assertEqual((config.host, config.port, config.workers), ("127.0.0.1", 8080, 1))
        # Nothing about a caller goes to the log, and no frame can fill the memory.
        self.assertEqual((config.access_log, config.server_header, config.ws_max_size),
                         (False, False, 65536))
        for name in entry.QUIET:
            self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING)

    def test_everything_is_there(self):
        with mock.patch.object(entry, "AnthropicLLM") as client:
            _, log = self.start(NDARA_PUBLIC_URL=PUBLIC_URL, TWILIO_ACCOUNT_SID=ACCOUNT_SID,
                                TWILIO_AUTH_TOKEN=AUTH_TOKEN, ANTHROPIC_API_KEY="test-key",
                                NDARA_SALT="test-salt", NDARA_ADMIN_TOKEN=OWNER)
            self.assertIs(self.created[0][1]["llm"], client.return_value)
            self.assertIn(PUBLIC_URL + INCOMING, log)
            self.assertNotRegex(log, "ERROR|WARNING")
            for secret in (AUTH_TOKEN, ACCOUNT_SID, "test-key", "test-salt", OWNER):
                self.assertNotIn(secret, log)
            client.return_value.signed_in = False
            _, log = self.start(NDARA_PUBLIC_URL=PUBLIC_URL, TWILIO_ACCOUNT_SID=ACCOUNT_SID,
                                TWILIO_AUTH_TOKEN=AUTH_TOKEN, NDARA_SALT="test-salt")
            self.assertIsNone(self.created[1][1]["llm"])
            self.assertRegex(log, "rules and keypad")
            self.assertRegex(log, "WARNING.*NDARA_ADMIN_TOKEN")
            self.assertNotIn("ERROR", log)
            _, log = self.start(NDARA_PUBLIC_URL=PUBLIC_URL, TWILIO_ACCOUNT_SID=ACCOUNT_SID,
                                TWILIO_AUTH_TOKEN=AUTH_TOKEN)
            self.assertRegex(log, "ERROR.*NDARA_SALT")
            self.assertNotIn("takes calls", log)


class Shutdown(VoiceTestCase):
    async def test_the_callers_hear_the_goodbye_before_the_sockets_close(self):
        order: list[str] = []

        class Line:
            async def close_calls(self) -> None:
                await asyncio.sleep(0.01)
                order.append("calls")

        async def shutdown(server: Any, sockets: Any = None) -> None:
            order.append("sockets")

        server = entry._Server(uvicorn.Config(mock.Mock()), Line())
        with mock.patch.object(uvicorn.Server, "shutdown", shutdown):
            await server.shutdown()
            self.assertEqual(order, ["calls", "sockets"])
            order.clear()
            server.force_exit = True                   # a second Ctrl+C does not wait
            await server.shutdown()
            self.assertEqual(order, ["sockets"])


class PublicReferences(unittest.TestCase):
    def test_the_tests_use_only_numbers_reserved_for_fiction(self):
        for path in (ROOT / "tests").glob("*voice*.py"):
            for number in re.findall(r'"\+1(\d{10})"', path.read_text(encoding="utf-8")):
                with self.subTest(path.name, number=number):
                    self.assertRegex(number, r"\A\d{3}555\d{4}\Z|\A2349013030\Z|\A8005551212\Z")


if __name__ == "__main__":
    unittest.main()
