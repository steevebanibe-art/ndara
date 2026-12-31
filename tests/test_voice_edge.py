"""The edge of the voice line: who may talk to the server, who may call and how much, and the TwiML
answers. Nothing to install."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from voice_fakes import (  # noqa: E402
    ACCOUNT_SID,
    CALL_SID,
    CALLER,
    FRENCH_CALLER,
    LINE,
    PUBLIC_URL,
    FakeClock,
    food_pulse,
    make_settings,
    sign,
)

from ndara.storage import Store  # noqa: E402
from ndara.voice.limits import (  # noqa: E402
    CALL_OVER,
    CALL_TAKEN,
    DAY_S,
    HOUR_S,
    Admission,
    CallGate,
)
from ndara.voice.security import (  # noqa: E402
    SessionTokens,
    TwilioGuard,
    is_hidden,
    is_owner,
    new_call_ref,
    read_caller,
    visitor_of,
)
from ndara.voice.twiml import (  # noqa: E402
    MAX_HINTS,
    ended_twiml,
    option_hints,
    refuse_twiml,
    relay_twiml,
)
from ndara.voice.types import Usage  # noqa: E402

INCOMING = "/voice/incoming"
FORM = {"CallSid": CALL_SID, "AccountSid": ACCOUNT_SID, "From": CALLER, "To": LINE,
        "Direction": "inbound", "CallerName": ""}


# --------------------------------------------------------------------------
# Signatures
# --------------------------------------------------------------------------

class Signatures(unittest.TestCase):
    def setUp(self):
        self.guard = TwilioGuard(make_settings())

    def test_the_example_of_the_twilio_documentation(self):
        """The one figure in these tests that we have not computed ourselves."""
        guard = TwilioGuard(make_settings(public_url="https://mycompany.com", auth_token="12345"))
        form = {"CallSid": "CA1234567890ABCDE", "Caller": "+12349013030", "Digits": "1234",
                "From": "+12349013030", "To": "+18005551212"}
        self.assertTrue(guard.webhook_ok("/myapp.php?foo=1&bar=2", form,
                                         "0/KCTR6DLpKmkAf8muzZqo1nDgQ="))

    def test_a_good_webhook(self):
        good = sign(PUBLIC_URL + INCOMING, FORM)
        self.assertTrue(self.guard.webhook_ok(INCOMING, FORM, good))
        backwards = dict(reversed(FORM.items()))       # the order of the fields does not count
        self.assertTrue(self.guard.webhook_ok(INCOMING, backwards, good))
        accents = {**FORM, "CallerName": "Zoé & C°"}
        self.assertTrue(self.guard.webhook_ok(INCOMING, accents,
                                              sign(PUBLIC_URL + INCOMING, accents)))

    def test_a_bad_webhook(self):
        good = sign(PUBLIC_URL + INCOMING, FORM)
        cases = {
            "another caller": (INCOMING, {**FORM, "From": "+12025550100"}, good),
            "one field more": (INCOMING, {**FORM, "Extra": "1"}, good),
            "one field less": (INCOMING, {"CallSid": CALL_SID}, good),
            "another route": ("/voice/ended", FORM, good),
            "a query": (INCOMING + "?a=1", FORM, good),
            "another account's token": (INCOMING, FORM, sign(PUBLIC_URL + INCOMING, FORM,
                                                             token="other")),
            "another host": (INCOMING, FORM, sign("https://evil.example.test" + INCOMING, FORM)),
            "no header": (INCOMING, FORM, None),
            "an empty header": (INCOMING, FORM, ""),
            "not ASCII": (INCOMING, FORM, "é" * 28),
            "cut short": (INCOMING, FORM, good[:-2]),
        }
        for name, (path, form, signature) in cases.items():
            with self.subTest(name):
                self.assertFalse(self.guard.webhook_ok(path, form, signature))

    def test_without_a_token_every_answer_is_no(self):
        guard = TwilioGuard(make_settings(auth_token="", account_sid=""))
        self.assertFalse(guard.webhook_ok(INCOMING, FORM, sign(PUBLIC_URL + INCOMING, FORM,
                                                               token="")))
        self.assertFalse(guard.socket_ok(sign("wss://voice.example.test/voice/relay", token="")))
        self.assertFalse(guard.account_ok(""))

    def test_the_socket(self):
        for scheme in ("wss", "https"):                # which one Twilio signs is not documented
            with self.subTest(scheme), self.assertLogs("ndara.voice.security", "INFO") as log:
                self.assertTrue(self.guard.socket_ok(
                    sign(f"{scheme}://voice.example.test/voice/relay")))
                self.assertIn(scheme, log.output[0])
        for url in ("wss://voice.example.test/", "ws://voice.example.test/voice/relay",
                    "wss://evil.example.test/voice/relay"):
            with self.subTest(url):
                self.assertFalse(self.guard.socket_ok(sign(url)))
        self.assertFalse(self.guard.socket_ok(None))

    def test_the_account(self):
        self.assertTrue(self.guard.account_ok(ACCOUNT_SID))
        for other in ("", "AC" + "0" * 32, ACCOUNT_SID + "0", "\ud800"):
            self.assertFalse(self.guard.account_ok(other))


class Tokens(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.tokens = SessionTokens(self.clock)

    def test_once(self):
        token = self.tokens.issue(CALL_SID)
        self.assertGreaterEqual(len(token), 40)
        self.assertTrue(self.tokens.redeem(token, CALL_SID))
        self.assertFalse(self.tokens.redeem(token, CALL_SID))

    def test_for_one_call(self):
        token = self.tokens.issue(CALL_SID)
        self.assertFalse(self.tokens.redeem(token, "CA" + "0" * 32))
        self.assertFalse(self.tokens.redeem(token, CALL_SID))      # used up by the attempt

    def test_for_a_minute(self):
        early, late = self.tokens.issue(CALL_SID), self.tokens.issue(CALL_SID)
        self.assertNotEqual(early, late)
        self.clock.advance(59.9)
        self.assertTrue(self.tokens.redeem(early, CALL_SID))
        self.clock.advance(0.1)
        self.assertFalse(self.tokens.redeem(late, CALL_SID))

    def test_an_invented_token(self):
        self.tokens.issue(CALL_SID)
        for token in ("", "invented", "é"):
            self.assertFalse(self.tokens.redeem(token, CALL_SID))
            self.assertFalse(self.tokens.redeem(token, ""))

    def test_old_tokens_do_not_pile_up(self):
        for _ in range(500):
            self.tokens.issue(CALL_SID)
            self.clock.advance(1)
        self.assertLessEqual(len(self.tokens._issued), 60)


# --------------------------------------------------------------------------
# Callers
# --------------------------------------------------------------------------

class Callers(unittest.TestCase):
    def read(self, settings: Any = None, **form: str) -> Any:
        return read_caller({**FORM, **form}, settings or make_settings(french_prefixes=("+237",)))

    def test_the_number_is_not_kept(self):
        caller = self.read()
        self.assertNotIn(CALLER[1:], repr(caller))
        self.assertEqual((caller.hidden, caller.language), (False, "en"))
        self.assertEqual(self.read(From=FRENCH_CALLER).language, "fr")

    def test_the_hash_depends_on_the_number_and_on_the_salt(self):
        self.assertEqual(self.read().hash, self.read().hash)
        self.assertNotEqual(self.read().hash, self.read(From=FRENCH_CALLER).hash)
        self.assertNotEqual(self.read().hash, self.read(make_settings(salt="another")).hash)

    def test_without_a_salt_no_hash_is_made(self):
        """A number is found again from its hash in seconds when the salt is known."""
        settings = make_settings(salt="")
        with mock.patch.dict("os.environ", {"NDARA_SALT": "from-the-environment"}):
            first, second = self.read(settings), self.read(settings)
        self.assertTrue(first.hidden)
        self.assertNotEqual(first.hash, second.hash)

    def test_a_call_that_we_place(self):
        """The person is at the other end: `From` is our own number."""
        placed = self.read(Direction="outbound-api", From=LINE, To=FRENCH_CALLER)
        self.assertEqual((placed.hash, placed.language),
                         (self.read(From=FRENCH_CALLER).hash, "fr"))

    def test_hidden_numbers(self):
        for number in ("", "anonymous", "Anonymous", "+266696687", "+7378742833", "+2562533",
                       "+8656696", "+86282452253", "Restricted", "unknown", "+464", "+2901234"):
            with self.subTest(number):
                self.assertTrue(is_hidden(number))
        for number in (CALLER, FRENCH_CALLER, "+4712345678", "+29012345", "client:alice"):
            with self.subTest(number):
                self.assertFalse(is_hidden(number))

    def test_two_hidden_callers_are_two_people(self):
        first, second = self.read(From="anonymous"), self.read(From="anonymous")
        self.assertTrue(first.hidden and second.hidden)
        self.assertNotEqual(first.hash, second.hash)

    def test_the_public_reference_says_nothing(self):
        names = {new_call_ref() for _ in range(200)}
        self.assertEqual(len(names), 200)
        for name in names:
            self.assertRegex(name, r"\Ac_[2-9a-hjkmnp-z]{8}\Z")


class OwnerAndVisitors(unittest.TestCase):
    def test_the_owner(self):
        settings = make_settings(admin_token="a-long-test-token-0001")
        self.assertTrue(is_owner(settings, "a-long-test-token-0001"))
        for token in (None, "", "a-long-test-token-0002", "a-long-test-token-000", "é", "\udc80"):
            with self.subTest(repr(token)):
                self.assertFalse(is_owner(settings, token))

    def test_without_a_token_nobody_is_the_owner(self):
        for token in (None, "", "anything"):
            self.assertFalse(is_owner(make_settings(admin_token=""), token))

    def test_the_address_of_a_visitor(self):
        for peer, forwarded, visitor in (
                ("8.8.4.4", "", "8.8.4.4"),
                ("8.8.4.4", "1.1.1.1", "8.8.4.4"),                 # not a proxy of ours
                ("10.0.0.7", "1.1.1.1", "1.1.1.1"),
                ("127.0.0.1", "9.9.9.9, 1.1.1.1, 10.2.3.4", "1.1.1.1"),    # the left is invented
                ("10.0.0.7", "", ""), ("10.0.0.7", "unknown, _hidden", ""), (None, "", ""),
                ("testclient", "", ""),
                ("2606:4700::1111", "", "2606:4700::/64"),
                ("2606:4700::2222", "", "2606:4700::/64")):        # one home, many addresses
            with self.subTest(peer=peer, forwarded=forwarded):
                self.assertEqual(visitor_of(peer, forwarded), visitor)


# --------------------------------------------------------------------------
# Limits
# --------------------------------------------------------------------------

NOON = 20_000 * DAY_S + 12 * HOUR_S                    # some day, 12:00 UTC


class Gate(unittest.TestCase):
    def setUp(self):
        self.now = FakeClock(NOON)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.calls = 0

    def gate(self, **limits: Any) -> CallGate:
        """Large limits, except those of the test."""
        roomy = {"max_concurrent": 1000, "calls_per_number_hour": 1000,
                 "calls_per_number_day": 1000, "calls_per_day": 1000, "daily_budget_usd": 1000.0}
        return CallGate(make_settings(**{**roomy, **limits}), self.store, now=self.now)

    def call(self, gate: CallGate, caller: str = "r_one", *, lasts: float | None = 0.0,
             hidden: bool = False) -> str:
        """One whole call. Returns the reason of a refusal, or nothing."""
        self.calls += 1
        sid = f"CA{self.calls:032d}"
        admission = gate.admit(sid, caller, hidden=hidden)
        self.assertEqual(admission.ok, not admission.reason)
        if admission.ok and lasts is not None:
            self.assertTrue(gate.attached(sid))
            self.now.advance(lasts)
            gate.release(sid, duration_s=lasts)
        return admission.reason

    # -- each limit --

    def test_the_sixth_call_of_a_number_within_an_hour(self):
        gate = self.gate(calls_per_number_hour=5)
        for _ in range(5):
            self.assertEqual(self.call(gate), "")
            self.now.advance(60)
        self.assertEqual(self.call(gate), "caller_hour")
        self.assertEqual(self.call(gate, "r_two"), "")             # someone else is welcome
        self.now.advance(HOUR_S - 5 * 60)
        self.assertEqual(self.call(gate), "")                      # an hour after the first one
        self.assertEqual(self.call(gate), "caller_hour")

    def test_a_refused_call_does_not_count(self):
        gate = self.gate(calls_per_number_hour=1)
        self.call(gate)
        for _ in range(10):
            self.now.advance(300)
            self.assertEqual(self.call(gate), "caller_hour")
        self.now.advance(601)
        self.assertEqual(self.call(gate), "")

    def test_the_thirteenth_call_of_a_number_within_a_day(self):
        gate = self.gate(calls_per_number_day=12)
        for _ in range(12):
            self.assertEqual(self.call(gate), "")
            self.now.advance(HOUR_S)
        self.assertEqual(self.call(gate), "caller_day")
        self.now.advance(12 * HOUR_S)                              # 24 hours after the first one
        self.assertEqual(self.call(gate), "")

    def test_hidden_callers_share_a_larger_allowance(self):
        gate = self.gate(calls_per_number_hour=2)
        for n in range(4):
            self.assertEqual(self.call(gate, f"anon_{n}", hidden=True), "")
        self.assertEqual(self.call(gate, "anon_7", hidden=True), "caller_hour")
        self.assertEqual(self.call(gate, "r_one"), "")

    def test_one_phone_cannot_close_the_line_for_the_others(self):
        """With the default limits, whether it hides its number or not."""
        for hidden in (True, False):
            with self.subTest(hidden=hidden):
                store = Store(":memory:")
                self.addCleanup(store.close)
                gate = CallGate(make_settings(), store, now=self.now)
                for _ in range(40):                                # all day long, seven minutes each
                    self.call(gate, "r_one", lasts=420, hidden=hidden)
                    self.now.advance(900)
                    if self.now() > NOON + 11 * HOUR_S:
                        break
                self.assertEqual(self.call(gate, "r_judge"), "")
                self.assertIsNone(gate.view()["closed"])
                self.now.advance(DAY_S)

    def test_the_calls_of_a_day_start_again_at_midnight(self):
        gate = self.gate(calls_per_day=3)
        for n in range(3):
            self.assertEqual(self.call(gate, f"r_{n}", lasts=30), "")
        self.assertEqual(self.call(gate, "r_4"), "day_total")
        self.assertEqual((gate.view()["calls_today"], gate.view()["closed"]), (3, "day_total"))
        self.now.advance(12 * HOUR_S - 91)
        self.assertEqual(self.call(gate, "r_5"), "day_total")
        self.now.advance(1)
        self.assertEqual(self.call(gate, "r_6", lasts=30), "")
        self.assertEqual((gate.view()["calls_today"], gate.view()["closed"]), (1, None))

    def test_which_calls_count_for_the_day(self):
        """Sixty calls of one second must not close the line for everyone."""
        gate = self.gate(calls_per_day=2)
        for n in range(60):
            self.assertEqual(self.call(gate, f"r_{n}", lasts=1), "")
        self.assertEqual(gate.view()["calls_today"], 0)
        self.assertAlmostEqual(gate.spent_today(), 60 * 0.0785)    # each of them is paid for

        gate.admit("CA-agrees", "r_a")
        gate.attached("CA-agrees")
        gate.agreed("CA-agrees")
        self.assertEqual(gate.view()["calls_today"], 1)
        gate.release("CA-agrees", duration_s=200)                  # once, not twice
        self.assertEqual(gate.view()["calls_today"], 1)
        self.call(gate, "r_b", lasts=19)
        self.assertEqual(gate.view()["calls_today"], 1)
        self.call(gate, "r_c", lasts=20)                           # has listened, says nothing
        self.assertEqual((gate.view()["calls_today"], gate.view()["closed"]), (2, "day_total"))
        gate.agreed("CA-unknown")
        self.assertEqual(gate.view()["calls_today"], 2)

    def test_the_fourth_call_at_the_same_time(self):
        gate = self.gate(max_concurrent=3)
        for n in range(3):
            self.assertEqual(gate.admit(f"CA{n}", f"r_{n}"), Admission(True))
            self.assertTrue(gate.attached(f"CA{n}"))
        self.assertEqual(gate.admit("CA4", "r_4"), Admission(False, "busy", spoken=True))
        self.assertEqual(gate.view(), {"active": 3, "max_concurrent": 3, "calls_today": 0,
                                       "max_calls_day": 1000, "closed": None})
        gate.release("CA1", duration_s=10)
        self.assertEqual(gate.admit("CA4", "r_4"), Admission(True))

    def test_the_line_can_be_closed(self):
        self.assertEqual(self.call(self.gate(enabled=False)), "disabled")
        self.assertEqual(self.call(self.gate(calls_per_day=0)), "day_total")
        self.assertEqual(self.call(self.gate(daily_budget_usd=0.0)), "budget")

    def test_someone_who_calls_too_often_is_told_apart_first(self):
        """Rejecting them costs nothing, while a busy line says so."""
        gate = self.gate(calls_per_number_hour=1, calls_per_day=1, max_concurrent=1)
        self.call(gate, lasts=None)
        gate.agreed("CA" + "1".zfill(32))
        self.assertEqual(self.call(gate), "caller_hour")
        self.assertEqual(self.call(gate, "r_two"), "day_total")

    def test_a_refusal_is_spoken_a_few_times_only(self):
        """An answered call is billed, so saying no must have an end, and a cost."""
        gate = self.gate(max_concurrent=1)
        gate.admit("CA-first", "r_first")
        gate.attached("CA-first")
        before = gate.spent_today()
        for n in range(6):
            self.assertEqual(gate.admit(f"CA{n}", "r_one"), Admission(False, "busy", spoken=n < 3))
        self.assertAlmostEqual(gate.spent_today() - before, 3 * 0.0085)
        self.assertTrue(gate.admit("CA7", "r_two").spoken)         # someone else hears why
        self.assertEqual([gate.admit(f"CA1{n}", f"anon_{n}", hidden=True).spoken
                          for n in range(8)], [True] * 6 + [False] * 2)
        gate.release("CA-first", duration_s=30)
        self.assertAlmostEqual(self.gate().spent_today(), gate.spent_today(), places=5)
        self.now.advance(HOUR_S)
        gate.admit("CA-next", "r_next")
        self.assertTrue(gate.admit("CA8", "r_one").spoken)

    def test_nothing_is_spent_to_say_that_the_line_is_closed(self):
        for limits, reason in (({"enabled": False}, "disabled"),
                               ({"daily_budget_usd": 0.0}, "budget"),
                               ({"calls_per_day": 0, "daily_budget_usd": 0.0}, "budget")):
            with self.subTest(reason):
                gate = self.gate(**limits)
                for n in range(200):
                    self.assertEqual(gate.admit(f"CA{n}", "r_one"), Admission(False, reason))
                self.assertEqual(gate.spent_today(), 0.0)
        self.assertEqual(gate.view()["closed"], "budget")
        self.assertTrue(self.gate(calls_per_day=0).admit("CA1", "r_one").spoken)

    # -- places --

    def test_a_place_waits_for_its_socket(self):
        gate = self.gate(max_concurrent=1)
        gate.admit("CA1", "r_one")
        self.now.advance(15)
        self.assertEqual(gate.view()["active"], 1)
        self.now.advance(0.1)
        self.assertEqual(gate.view()["active"], 0)
        self.assertEqual(gate.admit("CA2", "r_two"), Admission(True))
        self.assertFalse(gate.attached("CA1"))                     # too late, it is taken
        self.assertFalse(gate.attached("CA9"))

    def test_twilio_asks_twice_for_the_same_call(self):
        gate = self.gate(max_concurrent=1, calls_per_number_hour=1)
        self.assertEqual(gate.admit("CA1", "r_one"), Admission(True))
        self.assertEqual(gate.admit("CA1", "r_one"), Admission(True))
        self.assertEqual(gate.view()["active"], 1)

    def test_a_place_that_is_never_given_back(self):
        """A bug must not close the line for ever."""
        gate = self.gate(max_concurrent=1, max_call_s=420)
        gate.admit("CA1", "r_one")
        gate.attached("CA1")
        self.now.advance(420 + 119)
        self.assertEqual(gate.admit("CA2", "r_two").reason, "busy")
        self.now.advance(2)
        self.assertEqual(gate.admit("CA2", "r_two"), Admission(True))

    def test_many_calls_in_the_same_instant(self):
        gate = self.gate(max_concurrent=3)
        together = threading.Barrier(12)

        def ring(n: int) -> bool:
            together.wait()
            return gate.admit(f"CA{n}", f"r_{n}").ok

        with ThreadPoolExecutor(12) as pool:
            self.assertEqual(sum(pool.map(ring, range(12))), 3)

    # -- money --

    def test_minutes_are_counted_as_twilio_does(self):
        for seconds, minutes in ((0, 1), (1, 1), (60, 1), (61, 2), (200, 4)):
            with self.subTest(seconds):
                store = Store(":memory:")
                self.addCleanup(store.close)
                gate = CallGate(make_settings(), store, now=self.now)
                gate.admit("CA1", "r_one")
                gate.attached("CA1")
                gate.release("CA1", duration_s=seconds)
                gate.release("CA1", duration_s=500)                # a second time: nothing
                self.assertAlmostEqual(gate.spent_today(), minutes * 0.0785)

    def test_tokens_have_the_price_of_their_model(self):
        million = Usage(1_000_000, 1_000_000, 1_000_000, 1_000_000)
        for model, usd in (("claude-opus-5-6", 4 + 20 + 0.20 + 5),
                           ("claude-sonnet-5-6", 2 + 10 + 0.10 + 2.5),
                           ("claude-haiku-5-5", 0.10 + 0.50 + 0.01 + 0.125),
                           ("claude-new-1", 10 + 50 + 1 + 12.5)):       # the highest prices
            with self.subTest(model):
                gate = self.gate()
                gate.add_usage(model, million)
                self.assertAlmostEqual(gate.spent_today(), usd)

    def test_a_usual_call_costs_what_the_design_says(self):
        """Section 18: 0.35 to 0.40 USD for three and a half minutes."""
        gate = self.gate()
        gate.add_usage("claude-opus-5-6", Usage(cache_write_tokens=6000))          # pre-warm
        for turn in range(12):
            gate.add_usage("claude-opus-5-6", Usage(150, 120, 6000 + 250 * turn, 250))
        self.call(gate, lasts=210)
        self.assertTrue(0.33 < gate.spent_today() < 0.45, gate.spent_today())

    def test_the_budget_of_the_day(self):
        gate = self.gate(daily_budget_usd=1.0)
        gate.add_usage("claude-opus-5-6", Usage(output_tokens=45_000))             # 0.90 USD
        self.assertEqual(self.call(gate, lasts=None), "")          # it may cost 0.08 USD so far
        self.assertEqual(self.call(gate, "r_two"), "")
        self.assertEqual(self.call(gate, "r_three"), "budget")     # calls in progress count
        self.now.advance(12 * HOUR_S)
        self.assertEqual(self.call(gate, "r_three"), "")           # a new day

    def test_every_day_has_its_own_budget(self):
        gate = self.gate(daily_budget_usd=1.0)
        for day in range(3):
            with self.subTest(day=day):
                self.assertEqual(gate.spent_today(), 0.0)
                gate.add_usage("claude-opus-5-6", Usage(output_tokens=50_000))
                self.assertAlmostEqual(gate.spent_today(), 1.0)
                self.assertEqual(self.call(gate), "budget")
                self.now.advance(DAY_S)

    def test_a_call_in_progress_already_costs(self):
        gate = self.gate(max_call_s=420)
        gate.admit("CA1", "r_one")
        gate.attached("CA1")
        for more, minutes in ((10, 1), (60, 2), (HOUR_S, 9)):      # and never without an end
            self.now.advance(more)
            self.assertAlmostEqual(gate.spent_today(), minutes * 0.0785)

    # -- after a restart --

    def test_a_restart_with_the_real_clock(self):
        settings = make_settings(calls_per_number_hour=1)
        self.assertTrue(CallGate(settings, self.store, now=time.time).admit("CA1", "r_one").ok)
        again = CallGate(settings, self.store, now=time.time)
        self.assertEqual(again.admit("CA2", "r_one").reason, "caller_hour")

    def test_the_counters_survive_a_restart(self):
        limits = {"calls_per_number_hour": 3, "calls_per_day": 5}
        first = self.gate(**limits)
        for _ in range(3):
            self.call(first, lasts=90)
        first.add_usage("claude-opus-5-6", Usage(output_tokens=10_000))
        self.call(first, "r_two", lasts=90)
        again = self.gate(**limits)
        self.assertAlmostEqual(again.spent_today(), first.spent_today(), places=5)
        self.assertEqual(again.view(), first.view())
        self.assertEqual(self.call(again), "caller_hour")
        self.assertEqual(self.call(again, "r_three", lasts=90), "")
        self.assertEqual(self.call(again, "r_four"), "day_total")

    def test_a_call_cut_by_the_restart_counts_as_a_long_one(self):
        first = self.gate(max_call_s=420)
        self.call(first, lasts=60)
        self.call(first, "r_two", lasts=None)
        again = self.gate(max_call_s=420)
        self.assertAlmostEqual(again.spent_today(), (1 + 7) * 0.0785)
        self.assertEqual((again.view()["active"], again.view()["calls_today"]), (0, 2))

    def test_yesterday_is_not_today(self):
        first = self.gate()
        self.call(first, lasts=600)
        self.now.advance(13 * HOUR_S)
        again = self.gate(calls_per_number_day=1)
        self.assertEqual((again.spent_today(), again.view()["calls_today"]), (0.0, 0))
        self.assertEqual(self.call(again), "caller_day")           # still within 24 hours

    def test_the_log_holds_a_hash_and_a_cost(self):
        gate = self.gate()
        self.call(gate, "r_one")
        self.call(gate, "anon_x", hidden=True)
        lines = self.store.events_since("1970", [CALL_TAKEN, CALL_OVER])
        self.assertEqual([set(line["payload"]) for line in lines],
                         [{"t", "caller"}, {"t", "usd", "counted"}] * 2)
        self.assertEqual([line["payload"]["caller"] for line in lines[::2]], ["r_one", "hidden"])

    def test_the_hash_of_a_number_is_deleted_after_a_day(self):
        def left() -> int:
            return len(self.store.events_since("1970", [CALL_TAKEN, CALL_OVER]))

        def age(hours: float) -> None:
            at = datetime.now(timezone.utc) - timedelta(hours=hours)
            self.store.conn.execute("UPDATE events SET at=?", (at.isoformat(timespec="seconds"),))

        self.store.log("voice_latency", call="c_2222abcd")         # not one of these lines
        gate = CallGate(make_settings(), self.store, now=time.time)
        gate.admit("CA1", "r_one")
        gate.release("CA1", duration_s=30)
        age(23)
        gate.forget_old()
        self.assertEqual(left(), 2)                                # the limits still need them
        age(24.1)
        gate.forget_old()
        self.assertEqual(left(), 0)
        self.assertEqual(len(self.store.events_since("1970", ["voice_latency"])), 1)

        gate.admit("CA2", "r_two")
        age(25)
        CallGate(make_settings(), self.store, now=time.time)       # a restart does it too
        self.assertEqual(left(), 0)


# --------------------------------------------------------------------------
# TwiML
# --------------------------------------------------------------------------

DESIGN = """
<Response>
  <Connect action="https://HOST/voice/ended" method="POST">
    <ConversationRelay url="wss://HOST/voice/relay" language="en-US"
        ttsProvider="ElevenLabs" voice="UgBBYS2sOqTuMpoF3BR0-v4-0.4_0.8"
        transcriptionProvider="Deepgram" speechModel="nova-3-general"
        turnDetection="true" turnMinSilence="300" speechTimeout="2000"
        partialPrompts="true" includeInPrompt="turn-state" partialPromptOnHangup="false"
        interruptible="any" reportInputDuringAgentSpeech="any" dtmfDetection="true"
        echoPromptFiltering="true" applicationReconnect="true"
        events="speaker-events tokens-played" hints="supermarket,open-air market">
      <Language code="en-US" ttsProvider="ElevenLabs" voice="UgBBYS2sOqTuMpoF3BR0-v4-0.4_0.8"
          transcriptionProvider="Deepgram" speechModel="nova-3-general"/>
      <Language code="fr-FR" ttsProvider="ElevenLabs" voice="a5n9pJUnAhX4fn7lx3uo-v4-0.4_0.8"
          transcriptionProvider="Deepgram" speechModel="nova-3-general"/>
      <Parameter name="token" value="ONE-TIME-TOKEN"/>
    </ConversationRelay>
  </Connect>
</Response>"""


class Twiml(unittest.TestCase):
    def tree(self, element: ET.Element) -> Any:
        return (element.tag, element.attrib, (element.text or "").strip(),
                [self.tree(child) for child in element])

    def relay(self, **changes: Any) -> ET.Element:
        fields = {"language": "en", "token": "ONE-TIME-TOKEN", "hints": ""}
        settings = {k: v for k, v in changes.items() if k not in fields}
        fields.update((k, v) for k, v in changes.items() if k in fields)
        return ET.fromstring(relay_twiml(make_settings(**settings), **fields).encode())

    def test_it_is_the_one_of_the_design(self):
        self.assertEqual(self.tree(self.relay(public_url="https://HOST",
                                              hints="supermarket,open-air market")),
                         self.tree(ET.fromstring(DESIGN)))

    def test_a_call_in_french(self):
        relay = self.relay(language="fr").find(".//ConversationRelay")
        self.assertEqual((relay.get("language"), relay.get("voice")),
                         ("fr-FR", "a5n9pJUnAhX4fn7lx3uo-v4-0.4_0.8"))
        self.assertEqual([x.get("code") for x in relay.findall("Language")], ["en-US", "fr-FR"])

    def test_the_settings_reach_twilio(self):
        relay = self.relay(turn_min_silence_ms=450, speech_timeout_ms=1800, echo_filter=False
                           ).find(".//ConversationRelay")
        self.assertEqual([relay.get(name) for name in ("turnMinSilence", "speechTimeout",
                                                       "echoPromptFiltering", "hints")],
                         ["450", "1800", "false", None])

    def test_values_are_escaped(self):
        nasty = '"/><Dial>+12025550100</Dial>&'
        tree = self.relay(token=nasty, hints=nasty)
        self.assertEqual(tree.find(".//Parameter").get("value"), nasty)
        self.assertIsNone(tree.find(".//Dial"))

    def test_refusals(self):
        for reason in ("caller_hour", "caller_day", "disabled", "budget", "busy", "day_total"):
            document = refuse_twiml(reason, "en", spoken=False)
            self.assertEqual(self.tree(ET.fromstring(document.encode())),
                             ("Response", {}, "", [("Reject", {"reason": "busy"}, "", [])]))
        for lang, code, busy, closed in (("en", "en-US", "busy", "closed"),
                                         ("fr", "fr-FR", "occupées", "fermée")):
            for reason in ("busy", "day_total"):
                with self.subTest(lang=lang, reason=reason):
                    say, hang_up = ET.fromstring(
                        refuse_twiml(reason, lang, spoken=True).encode())
                    self.assertEqual((say.tag, say.get("language"), hang_up.tag),
                                     ("Say", code, "Hangup"))
                    self.assertIn(busy if reason == "busy" else closed, say.text)

    def test_after_the_conversation(self):
        for status in ("ended", "completed", "", "something-new"):
            self.assertEqual([x.tag for x in ET.fromstring(ended_twiml(status, "en").encode())],
                             ["Hangup"])
        say, _ = ET.fromstring(ended_twiml("failed", "fr").encode())
        self.assertEqual(say.get("language"), "fr-FR")
        self.assertIn("problème technique", say.text)

    def test_the_words_to_expect(self):
        q = food_pulse()
        for lang, some in (("en", {"supermarket", "open-air market", "meat or fish"}),
                           ("fr", {"supermarché", "marché", "fruits et légumes"})):
            with self.subTest(lang):
                hints = option_hints(q, lang).split(",")
                self.assertLessEqual(some, set(hints))
                self.assertLessEqual(len(hints), MAX_HINTS)
                self.assertEqual(len(hints), len(set(hints)))
                self.assertTrue(all(h == h.strip() and h for h in hints))
                self.assertFalse({"yes", "no", "oui", "non"} & set(hints))      # it knows them

    def test_a_short_list_of_words(self):
        """Two for each choice and fifty in all, each of them once."""
        def step(n: int) -> Any:
            labels = [f"word {n}", " a, b " if n % 2 else "", f"third {n}"]
            return SimpleNamespace(type="single_choice",
                                   options=[SimpleNamespace(labels={"en": labels}),
                                            SimpleNamespace(labels={"fr": ["mot"]})])

        def hints(size: int) -> list[str]:
            q = SimpleNamespace(steps=[step(n) for n in range(size)])
            return option_hints(q, "en").split(",")            # type: ignore[arg-type]

        self.assertEqual(hints(4), ["word 0", "word 1", "a b", "word 2", "word 3"])
        self.assertEqual(len(hints(80)), 50)


# --------------------------------------------------------------------------
# The commands of the owner
# --------------------------------------------------------------------------

class OwnerScript(unittest.TestCase):
    """scripts/voice_owner.py, with a small server in the place of the line."""

    TOKEN = "a-long-test-token-0001"
    REF = "c_2222abcd"

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "voice_owner", ROOT / "scripts" / "voice_owner.py")
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)

    def server(self, status: int = 200, body: Any = None, **headers: str) -> str:
        """The address of a server that always gives the same answer."""
        self.asked: list[tuple[str, str, str | None]] = []
        asked = self.asked

        class Handler(BaseHTTPRequestHandler):
            def answer(self) -> None:
                asked.append((self.command, self.path, self.headers.get("X-NDARA-Admin-Token")))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            do_GET = do_POST = answer

            def log_message(self, *_: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def run_script(self, *arguments: str, **env: str) -> tuple[Any, str]:
        """The exit code, or the message of the exit, and everything that was written."""
        env = {"NDARA_ADMIN_TOKEN": self.TOKEN, **env}
        written = io.StringIO()
        with contextlib.redirect_stdout(written), contextlib.redirect_stderr(written):
            try:
                code = self.script.main(list(arguments), env)
            except SystemExit as stop:
                code = stop.code
        return code, written.getvalue()

    def test_the_words_that_wait(self):
        url = self.server(body={"waiting": [
            {"call": self.REF, "step_id": "hardest_food", "at": "2027-01-08T10:15:04+00:00",
             "words": "Beef, it's crazy."}]})
        code, shown = self.run_script("words", "--url", url)
        self.assertEqual((code, self.asked), (0, [("GET", "/api/owner/words", self.TOKEN)]))
        self.assertIn(f"{self.REF}  2027-01-08T10:15  hardest_food: Beef, it's crazy.", shown)
        self.assertIn("1 to read.", shown)

    def test_nothing_waits(self):
        code, shown = self.run_script("words", NDARA_PUBLIC_URL=self.server(body={"waiting": []}))
        self.assertEqual((code, shown), (0, "Nothing to read.\n"))

    def test_show_and_erase(self):
        for what, body, words in (
                ("show", {"call": self.REF, "shown": True}, "may now quote"),
                ("erase", {"call": self.REF, "erased": True}, "is erased"),
                ("erase", {"call": self.REF, "erased": False}, "in progress")):
            with self.subTest(what, body=body):
                code, shown = self.run_script(what, self.REF, "--url", self.server(body=body))
                self.assertEqual((code, self.asked), (0, [
                    ("POST", f"/api/owner/calls/{self.REF}/{what}", self.TOKEN)]))
                self.assertIn(words, shown)
                self.assertNotIn(self.TOKEN, shown)

    def test_the_server_says_no(self):
        message, _ = self.run_script("show", self.REF, "--url", self.server(409, b"in progress"))
        self.assertEqual(message, "The server refused (409): in progress")
        message, _ = self.run_script("words", "--url", self.server(200, b"<html>"))
        self.assertIn("No answer from", message)

    def test_the_token_never_leaves_for_another_site(self):
        elsewhere = self.server()
        never_asked = self.asked
        message, _ = self.run_script("words", "--url", self.server(302, b"", Location=elsewhere))
        self.assertIn("refused (302)", message)
        self.assertEqual(never_asked, [])
        for url in ("http://voice.example.test", "ftp://127.0.0.1", "voice.example.test",
                    "http://127.0.0.1.example.test"):
            with self.subTest(url), mock.patch.object(self.script, "ask") as ask:
                message, _ = self.run_script("words", "--url", url)
                self.assertIn("must begin with https://", message)
                ask.assert_not_called()

    def test_what_is_missing(self):
        with mock.patch.object(self.script, "ask") as ask:
            self.assertIn("NDARA_ADMIN_TOKEN", self.run_script("words", NDARA_ADMIN_TOKEN=" ")[0])
            for arguments in (("show",), ("erase", "../words"), ("erase", "c_2222abcd/show"), ()):
                with self.subTest(arguments):
                    self.assertEqual(self.run_script(*arguments)[0], 2)
            ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
