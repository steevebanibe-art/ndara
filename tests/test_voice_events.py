"""The live feed and the public page (docs/voice_design.md, section 17).

Standard library only. The page and the server each keep a picture of the calls, from the same
events: the last tests run the script of the page in Node and compare the two. They are skipped
where Node is missing.
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import shutil
import subprocess
import sys
import unittest
from collections import Counter
from dataclasses import asdict, fields
from html.parser import HTMLParser
from pathlib import Path
from typing import get_args
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ndara.voice.events import (  # noqa: E402
    MAX_LINES,
    MAX_TURNS,
    EventBus,
    LiveEvent,
    TooManyReaders,
    public,
    sse_frame,
)
from ndara.voice.latency import LatencyBook, TurnLatency  # noqa: E402
from ndara.voice.types import CloseReason, Phase  # noqa: E402

VOICE = ROOT / "ndara" / "voice"
STATIC = ROOT / "web" / "static"
LIVE_JS = STATIC / "live.js"
NODE = shutil.which("node")

CALL, OTHER = "c_7h2k9q4m", "c_other000"
NUMBER = "+14155552671"
CALL_SID = "CA" + "0123456789abcdef" * 2


# --------------------------------------------------------------------------
# Events, as the session and the desk send them
# --------------------------------------------------------------------------

def started(language="en"):
    return "call.started", {"language": language, "demo": True}


def phase(name):
    return "call.phase", {"phase": name}


def agreed(granted=True, method="voice"):
    return "call.consent", {"granted": granted, "method": method}


def asked(step_id, *, again=False):
    return "question.asked", {"step_id": step_id, "kind": "numeric", "text": f"{step_id}?",
                              "position": 1, "total": 8, "again": again}


def agent(kind, text, step_id=None, **more):
    return "agent.said", {"kind": kind, "text": text, "step_id": step_id, **more}


def caller(text, *, over=False):
    return "caller.said", {"text": text, "over_speech": over}


def keys(digits, *, accepted=True):
    return "keypad.input", {"digits": digits, "accepted": accepted}


def interrupted(heard, kind, step_id=None):
    return "agent.interrupted", {"heard": heard, "kind": kind, "step_id": step_id,
                                 "question_fraction": 0.5, "exact": True}


def recorded(step_id, label, **more):
    return "answer.recorded", {"step_id": step_id, "kind": "number", "code": "NUM", "number": 5.0,
                               "label": label, "unit": None, "method": "voice", "path": "llm",
                               "flags": [], **more}


def corrected(step_id, old, new, **more):
    return "answer.corrected", {**recorded(step_id, new)[1], "old_label": old, "new_label": new,
                                "reopened": [], "dropped": [], **more}


def rejected(step_id, reason, **more):
    return "answer.rejected", {"step_id": step_id, "reason": reason, **more}


def measured(total_ms, *, path="llm", **more):
    model = total_ms - 20 if path == "llm" else 0
    figures = {"turn": 1, "path": path, "step_id": "veg_days", "total_ms": total_ms,
               "server_ms": total_ms - model, "model_ms": model, "output_ms": 0,
               "speaking_ms": None, "filler": False, "rounds": 1, "tool": None, "model": None,
               "fallback": False, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    return "turn.latency", asdict(TurnLatency(**{**figures, **more}))


def ended(reason="completed"):
    return "call.ended", {"reason": reason, "disposition": "complete", "answered": 8, "total": 8,
                          "duration_s": 182.4}


def play(*story, bus=None, call=CALL):
    """A bus on which these events of one call have been published."""
    bus = bus or EventBus()
    for kind, data in story:
        bus.publish(kind, data, call=call)
    return bus


def picture(*story):
    """The call as a page that opens now would get it."""
    return play(started(), *story).state()["calls"][0]


async def take(reader, count):
    """The next events, which must be there already."""
    return [await asyncio.wait_for(anext(reader), 1) for _ in range(count)]


# --------------------------------------------------------------------------
# One event on the wire
# --------------------------------------------------------------------------

class TestFrame(unittest.TestCase):
    def test_documented_fields(self):
        frame = sse_frame(LiveEvent(412, "2027-01-08T10:15:04.120Z", CALL, "call.phase",
                                    {"phase": "consent"}))
        self.assertEqual(frame.split("\n"), [
            "id: 412", "event: call.phase",
            'data: {"v":1,"seq":412,"ts":"2027-01-08T10:15:04.120Z","call":"c_7h2k9q4m",'
            '"type":"call.phase","data":{"phase":"consent"}}', "", ""])

    def test_words_cannot_break_a_frame(self):
        words = "a\nb\r\n\ndata: {}\n\u2028c\u0085\x00 \ud800 d\u00e9j\u00e0"
        frame = sse_frame(LiveEvent(1, "", CALL, "caller.said", {"text": words}))
        self.assertEqual(len(frame.splitlines()), 4)
        body = frame.encode("utf-8").decode("utf-8").split("data: ", 1)[1]
        self.assertEqual(json.loads(body)["data"]["text"], words)

    def test_time_is_utc_with_milliseconds(self):
        event = EventBus().publish("limits", {})
        self.assertRegex(event.ts, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


# --------------------------------------------------------------------------
# What may be shown
# --------------------------------------------------------------------------

class TestPublic(unittest.TestCase):
    def test_private_keys_are_removed_at_any_depth_and_in_any_spelling(self):
        seen = public({
            "from": NUMBER, "To": NUMBER, "call_sid": CALL_SID, "caller_hash": "9f8e",
            "token": "s3cret", "calls": [{"CallSid": CALL_SID, "sessionId": "VX1", "Token": "x",
                                          "step_id": "veg_days"}]})
        self.assertEqual(seen, {"calls": [{"step_id": "veg_days"}]})

    def test_phone_numbers_are_hidden_however_they_are_written(self):
        for words in (NUMBER, "(415) 555-2671", "415.555.2671", "4, 1, 5, 5, 5, 5, 2, 6, 7, 1",
                      "+237 6 00 00 00 00", "06 12 34 56 78",
                      "four one five, five five five, two six seven one",
                      "Oh six, twelve, thirty-four, fifty-six, seventy-eight",
                      "z\u00e9ro six douze trente-quatre cinquante-six soixante-dix-huit",
                      "six quatre-vingt-dix-neuf douze trente"):
            with self.subTest(words):
                self.assertEqual(public(f"call me on {words}, please"),
                                 "call me on [TEL], please")

    def test_twilio_ids_and_addresses_are_hidden(self):
        self.assertEqual(public(f"call {CALL_SID} failed"), "call [ID] failed")
        self.assertEqual(public("write to ada@example.com"), "write to [EMAIL]")

    def test_answers_are_left_alone(self):
        for words in ("120 dollars", "between 100 and 150, maybe 200", "$1,250.50 in 2026",
                      "one or two, three at most", "four of us, five on Sundays",
                      "c'est le riz", "claude-opus-5-6", "claude-haiku-4-5-20251001"):
            with self.subTest(words):
                self.assertEqual(public(words), words)

    def test_the_result_is_plain_json_and_the_original_does_not_change(self):
        original = {"nan": float("nan"), "far": float("-inf"), "few": (1, None, True), "one": {3},
                    5: Path("a"), "deep": [{"from": NUMBER, "text": NUMBER}]}
        before = copy.deepcopy(original)
        self.assertEqual(json.loads(json.dumps(public(original), allow_nan=False)),
                         {"nan": None, "far": None, "few": [1, None, True], "one": [3], "5": "a",
                          "deep": [{"text": "[TEL]"}]})
        self.assertEqual(original["deep"], before["deep"])

    def test_nothing_private_goes_through_the_bus(self):
        """Design, section 1, rule 7."""
        bus = play(started(), agreed(), asked("food_spend_week"),
                   ("caller.said", {"text": f"My number is {NUMBER}", "over_speech": False,
                                    "from": NUMBER, "call_sid": CALL_SID}),
                   agent("reply", f"I heard {NUMBER}, {CALL_SID}"),
                   recorded("food_spend_week", NUMBER))
        everything = json.dumps(bus.state()) + "".join(sse_frame(e) for e in bus._events)
        for secret in (NUMBER, NUMBER[2:], CALL_SID):
            self.assertNotIn(secret, everything)
        self.assertIn("My number is [TEL]", everything)


# --------------------------------------------------------------------------
# The bus and its readers
# --------------------------------------------------------------------------

class TestBus(unittest.IsolatedAsyncioTestCase):
    async def assertQuiet(self, reader):
        """No event is waiting. The interrupted wait must not lose the next one."""
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(anext(reader), 0.01)

    async def test_a_reader_gets_what_it_missed_then_what_is_new(self):
        bus = EventBus()
        first, second = (bus.publish("limits", {"active": n}) for n in (1, 2))
        self.assertEqual(second.seq, first.seq + 1)
        async with bus.subscribe(first.seq) as reader:
            self.assertEqual(await take(reader, 1), [second])
            await self.assertQuiet(reader)
            third = bus.publish("limits", {"active": 3})
            self.assertEqual(await take(reader, 1), [third])

    async def test_from_the_beginning_or_from_now(self):
        bus = EventBus()
        old = [bus.publish("limits", {"active": n}) for n in range(3)]
        async with bus.subscribe(0) as everything, bus.subscribe() as from_now:
            new = bus.publish("limits", {"active": 3})
            self.assertEqual(await take(everything, 4), [*old, new])
            self.assertEqual(await take(from_now, 1), [new])

    async def test_an_event_that_arrives_wakes_every_reader(self):
        bus = EventBus()
        async with bus.subscribe() as one, bus.subscribe() as two:
            waiting = [asyncio.ensure_future(anext(reader)) for reader in (one, two)]
            await asyncio.sleep(0)
            event = bus.publish("limits", {})
            self.assertEqual(await asyncio.wait_for(asyncio.gather(*waiting), 1), [event, event])

    async def test_missing_events_are_announced_by_a_resync(self):
        bus = EventBus(buffer=3)
        sent = [bus.publish("limits", {"active": n}) for n in range(5)]    # two of them are gone
        async with bus.subscribe(sent[1].seq) as in_time:
            self.assertEqual(await take(in_time, 3), sent[2:])
        for too_old in (0, sent[0].seq):
            async with bus.subscribe(too_old) as reader:
                note, = await take(reader, 1)
                self.assertEqual((note.type, note.call, note.seq, note.data),
                                 ("resync", None, sent[-1].seq, {}))
                await self.assertQuiet(reader)                             # told once
                new = bus.publish("limits", {})
                self.assertEqual(await take(reader, 1), [new])
                sent.append(new)

    async def test_a_slow_reader_never_holds_the_call(self):
        bus = EventBus(buffer=10)
        async with bus.subscribe() as slow:
            for n in range(1000):
                bus.publish("limits", {"active": n})
            self.assertEqual(len(bus._events), 10)
            self.assertEqual([e.type for e in await take(slow, 1)], ["resync"])

    async def test_after_a_restart_an_old_number_is_recognized(self):
        with mock.patch("time.time_ns", return_value=5_000_000_000):
            earlier = EventBus()
        last = earlier.publish("limits", {})
        bus = EventBus()
        bus.publish("limits", {})
        for unknown in (last.seq, bus.state()["seq"] + 1, -1):
            async with bus.subscribe(unknown) as reader:
                self.assertEqual([e.type for e in await take(reader, 1)], ["resync"])

    async def test_readers_are_counted(self):
        bus = EventBus(max_readers=1)
        late = bus.subscribe()
        async with bus.subscribe():
            with self.assertRaises(TooManyReaders):
                bus.subscribe()
            with self.assertRaises(TooManyReaders):
                await late.__aenter__()
        async with late:                                                   # the place is free again
            pass

    async def test_the_greediest_visitor_gives_a_place_back(self):
        bus = EventBus(max_readers=4)
        greedy = [bus.subscribe(visitor="1.1.1.1") for _ in range(4)]
        readers = [await one.__aenter__() for one in greedy]
        with self.assertRaises(TooManyReaders):                            # not to themselves
            bus.subscribe(visitor="1.1.1.1")
        waiting = asyncio.ensure_future(anext(readers[0]))
        await asyncio.sleep(0)
        async with bus.subscribe(visitor="8.8.8.8") as other:
            with self.assertRaises(StopAsyncIteration):                    # the oldest one ends
                await asyncio.wait_for(waiting, 1)
            event = bus.publish("limits", {})
            self.assertEqual(await take(other, 1), [event])
            self.assertEqual(await take(readers[1], 1), [event])
            with self.assertRaises(TooManyReaders):                        # three each is fair
                bus.subscribe(visitor="8.8.4.4")
        for one in greedy:
            await one.__aexit__(None, None, None)
        self.assertEqual(len(bus._readers), 0)

    async def test_visitors_that_cannot_be_told_apart_are_never_dropped(self):
        bus = EventBus(max_readers=4)
        for _ in range(4):
            await bus.subscribe().__aenter__()
        with self.assertRaises(TooManyReaders):
            bus.subscribe()
        self.assertEqual(len(bus._readers), 4)

    async def test_the_snapshot_and_the_stream_meet(self):
        """What the page does: load the snapshot, then follow from its number."""
        bus = play(started())
        since = bus.state()["seq"]
        said = bus.publish(*caller("Four."), call=CALL)                    # between the two
        async with bus.subscribe(since) as reader:
            self.assertEqual(await take(reader, 1), [said])


class TestErasure(unittest.IsolatedAsyncioTestCase):
    async def test_an_erased_call_leaves_the_page_and_the_buffer(self):
        """Design, section 21, scenario 17."""
        bus = play(started(), agreed(), caller("Rice is hard to pay for."))
        play(started(), agreed(), caller("I skip meat."), bus=bus, call=OTHER)
        bus.publish("results", {"calls": 2, "steps": {"hardest_food": {
            "n": 1, "recent": ["Rice is hard to pay for."]}}})
        async with bus.subscribe(0) as slow:
            await take(slow, 2)                                            # not the words yet
            bus.publish("call.erased", {}, call=CALL)
            play(agent("closing", "Your answers are deleted."), ended("erased"), bus=bus)

            left = json.dumps([bus.state(), [sse_frame(e) for e in bus._events]])
            self.assertNotIn("Rice", left)
            self.assertNotIn("deleted", left)
            self.assertIn("I skip meat.", left)
            self.assertEqual([c["call"] for c in bus.state()["calls"]], [OTHER])

            seen = await take(slow, 4)
            self.assertEqual([(e.type, e.call) for e in seen],
                             [("call.started", OTHER), ("call.consent", OTHER),
                              ("caller.said", OTHER), ("call.erased", CALL)])
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(anext(slow), 0.01)


# --------------------------------------------------------------------------
# The picture of a call
# --------------------------------------------------------------------------

class TestPicture(unittest.TestCase):
    def test_a_whole_call(self):
        call = picture(
            phase("consent"), agent("announcement", "Hello."), agent("consent", "Do you agree?"),
            caller(None), agreed(), phase("interview"),
            asked("household_size"), agent("question", "How many?", "household_size"),
            caller("Five of us."), recorded("household_size", "5"),
            measured(830), ("call.language", {"language": "fr"}),
            ("call.mode", {"mode": "rules", "reason": "timeout"}), ended())
        self.assertEqual({key: call[key] for key in ("call", "language", "phase", "mode",
                                                     "consent")},
                         {"call": CALL, "language": "fr", "phase": "interview", "mode": "rules",
                          "consent": {"granted": True, "method": "voice"}})
        self.assertEqual([(line["who"], line["kind"], line["text"]) for line in
                          call["transcript"]],
                         [("agent", "announcement", "Hello."), ("agent", "consent",
                                                                "Do you agree?"),
                          ("caller", "words", None), ("agent", "question", "How many?"),
                          ("caller", "words", "Five of us.")])
        answer, = call["answers"]
        self.assertEqual((answer["label"], answer["said"], answer["previous"], answer["dropped"]),
                         ("5", "Five of us.", [], False))
        self.assertEqual([turn["total_ms"] for turn in call["latency"]], [830])
        self.assertEqual(call["ended"]["disposition"], "complete")

    def test_calls_are_listed_newest_first_and_only_the_last_ones(self):
        bus = EventBus(keep_calls=3)
        for n in range(5):
            play(started(), bus=bus, call=f"c_{n}")
        play(caller("Too late."), bus=bus, call="c_0")
        self.assertEqual([c["call"] for c in bus.state()["calls"]], ["c_4", "c_3", "c_2"])

    def test_length_is_limited(self):
        call = picture(*(caller(str(n)) for n in range(MAX_LINES + 5)),
                       *(measured(n + 100) for n in range(MAX_TURNS + 5)))
        self.assertEqual([call["transcript"][0]["text"], len(call["transcript"])],
                         ["5", MAX_LINES])
        self.assertEqual([call["latency"][0]["total_ms"], len(call["latency"])], [105, MAX_TURNS])

    def test_a_snapshot_does_not_change_afterwards(self):
        bus = play(started(), asked("veg_days"), agent("question", "How many days?", "veg_days"))
        snapshot = bus.state()
        before = copy.deepcopy(snapshot)
        play(interrupted("How", "question", "veg_days"), caller("Three"),
             rejected("veg_days", "conflict"), recorded("veg_days", "3"),
             corrected("veg_days", "3", "4"), measured(700), ended(), bus=bus)
        self.assertEqual(snapshot, before)

    # -- what was heard --

    def heard(self, *story):
        return [line["heard"] for line in picture(*story)["transcript"]]

    def test_a_cut_falls_in_the_right_line(self):
        ack, question = agent("ack", "Okay."), agent("question", "Where do you shop?", "main_shop")
        after = caller("At the market")
        self.assertEqual(self.heard(ack, question, interrupted(
            "Okay. Where do you", "question", "main_shop"), after),
            [None, "Where do you", None])
        self.assertEqual(self.heard(ack, question, interrupted("Oka", "ack"), after),
                         ["Oka", "", None])
        self.assertEqual(self.heard(ack, question, interrupted("", "ack"), after),
                         ["", "", None])
        self.assertEqual(self.heard(agent("reply", "So four?"), agent("reply", "Is that right?"),
                                    interrupted("So fo", "reply"), after), ["So fo", "", None])

    def test_the_same_question_twice_is_cut_the_second_time(self):
        question = agent("question", "How many days?", "veg_days")
        self.assertEqual(self.heard(question, caller("Sorry?"), question, interrupted(
            "How", "question", "veg_days")), [None, None, "How"])
        self.assertEqual(self.heard(question, question, interrupted(
            "How many days? How many", "question", "veg_days")), [None, "How many"])

    def test_a_cut_before_the_first_word_of_a_reply(self):
        """The reply is published once it is cut: nothing of it may be in what was heard."""
        self.assertEqual(self.heard(caller("Why?"), agent("reply", "Good question."),
                                    interrupted("", "reply")), [None, ""])

    def test_a_cut_that_cannot_be_placed(self):
        question = agent("question", "How many days?", "veg_days")
        self.assertEqual(self.heard(question, interrupted(None, "reply")), [None])
        self.assertEqual(self.heard(question, interrupted("", None)), [None])
        self.assertEqual(self.heard(caller("Hello"), interrupted("How", "question")), [None])
        self.assertEqual(self.heard(question, caller("Three"), interrupted("How", "question")),
                         [None, None])

    # -- what is written down --

    def answers(self, *story):
        return {a["step_id"]: a for a in picture(*story)["answers"]}

    def test_a_correction_keeps_the_values_it_replaces(self):
        answer = self.answers(
            recorded("household_size", "4"), corrected("household_size", "4", "5"),
            corrected("household_size", "5", "5"), corrected("household_size", "5", "6"),
        )["household_size"]
        self.assertEqual((answer["label"], answer["previous"]), ("6", ["4", "5"]))
        # The page was opened after the first answer had left the picture.
        self.assertEqual(self.answers(corrected("veg_days", "2", "3"))["veg_days"]["previous"],
                         ["2"])

    def test_answers_that_no_longer_apply(self):
        story = (recorded("ate_less", "Yes"), recorded("cut_first", "Meat"),
                 corrected("ate_less", "Yes", "No", dropped=["cut_first"]))
        answers = self.answers(*story)
        self.assertEqual([answers["cut_first"]["dropped"], answers["ate_less"]["dropped"]],
                         [True, False])
        again = self.answers(*story, corrected("ate_less", "No", "Yes", reopened=["cut_first"]),
                             recorded("cut_first", "Bread"))["cut_first"]
        self.assertEqual((again["dropped"], again["label"], again["previous"]),
                         (False, "Bread", ["Meat"]))

    def test_words_kept_beside_the_code(self):
        question = agent("question", "How many?", "household_size")
        for story, said in (
            ((question, caller("Me and my three kids."), agent("reply", "So four?"),
              caller("Yes.")), "Me and my three kids. / Yes."),
            ((caller("Hello?"), question, caller("Four.")), "Four."),
            ((question, caller("Four."), caller(None)), "Four."),
            ((question, caller(None)), None),
            ((question,), None),
        ):
            with self.subTest(said):
                answer = self.answers(*story, recorded("household_size", "4"))
                self.assertEqual(answer["household_size"]["said"], said)

    def test_keys_kept_beside_the_code(self):
        answer = self.answers(caller("Hold on."), keys("9", accepted=False), keys("2"),
                              recorded("main_shop", "Market", method="dtmf", path="keypad"))
        self.assertEqual(answer["main_shop"]["said"], "2")

    def test_a_question_that_was_given_up(self):
        answer = self.answers(asked("veg_days"), caller("Well"),
                              rejected("veg_days", "not_understood", gave_up=True))["veg_days"]
        self.assertEqual((answer["kind"], answer["label"], answer["said"]), ("unclear", "", None))

    def test_a_refused_answer_shows_under_the_open_question_only(self):
        ask = asked("veg_days")
        story = (ask, rejected("veg_days", "number_not_heard"),
                 rejected("household_size", "conflict"),
                 rejected("veg_days", "not_understood", gave_up=False))
        call = picture(*story)
        self.assertEqual(call["question"]["refused"], ["number_not_heard", "not_understood"])
        self.assertEqual(call["answers"], [])
        self.assertEqual(picture(*story, asked("veg_days", again=True))["question"]["refused"],
                         ["number_not_heard", "not_understood"])
        self.assertEqual(picture(*story, asked("hardest_food"))["question"]["refused"], [])
        self.assertIsNone(picture(*story, phase("wrap_up"))["question"])


# --------------------------------------------------------------------------
# The files of the page
# --------------------------------------------------------------------------

class _Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags, self.words = [], []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.words.append(data)


class TestPageFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "live.html").read_text(encoding="utf-8")
        cls.css = (STATIC / "live.css").read_text(encoding="utf-8")
        cls.js = LIVE_JS.read_text(encoding="utf-8")
        cls.page = _Page(cls.html)
        cls.words = " ".join(" ".join(cls.page.words).split())

    def constant(self, name):
        """The text between the brackets of a constant of live.js."""
        return re.search(rf"^const {name} = [\[{{](.*?)^[\]}}];", self.js, re.M | re.S).group(1)

    def test_what_callers_say_is_never_read_as_html(self):
        for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                      "new Function", "DOMParser", "createContextualFragment", "srcdoc"):
            self.assertNotIn(risky, self.js)

    def test_the_security_policy_of_the_server_lets_everything_through(self):
        """Nothing inline, and no other site than the two font hosts."""
        for tag, attrs in self.page.tags:
            self.assertNotEqual(tag, "style")
            self.assertFalse({name for name in attrs if name.startswith("on")} | {"style"} & set(
                attrs), attrs)
            if tag == "script":
                self.assertTrue(attrs["src"].startswith("/static/"))
            for address in (attrs.get("href"), attrs.get("src")):
                self.assertRegex(address or "#", r"^(#|/static/|data:image/svg\+xml,|"
                                                 r"https://fonts\.(googleapis|gstatic)\.com)")
        self.assertNotIn("http", self.js)
        self.assertNotIn("url(", self.css)
        self.assertNotIn("@import", self.css)

    def test_every_element_that_the_script_looks_for_is_there_once(self):
        ids = Counter(attrs["id"] for _, attrs in self.page.tags if "id" in attrs)
        self.assertEqual(set(ids.values()), {1})
        self.assertLessEqual(set(re.findall(r'(?:\$|write)\("([\w-]+)"', self.js)), set(ids))
        targets = {attrs["href"][1:] for _, attrs in self.page.tags
                   if attrs.get("href", "").startswith("#")}
        targets |= {attrs["aria-labelledby"] for _, attrs in self.page.tags
                    if "aria-labelledby" in attrs}
        self.assertLessEqual(targets, set(ids))

    def test_what_the_page_must_say(self):
        """Design, sections 16 to 18."""
        for words in ("Demo calls, not a representative sample", "What we cannot measure",
                      "885 ms", "1,100 ms at most", "1,115 ms from mouth to ear",
                      "not our results", "Twilio", "Anthropic", "30 days", "delete my answers",
                      "Never your phone number", "even what you say before you agree",
                      "neither saved nor shown", "After the call, ask"):
            self.assertIn(words, self.words)

    def test_no_phone_number_is_written_in_the_files(self):
        self.assertEqual(public(self.words), self.words)

    def test_reduced_motion(self):
        self.assertIn("prefers-reduced-motion", (STATIC / "style.css").read_text("utf-8"))
        self.assertNotIn('behavior: "smooth"', self.js)

    def test_the_page_listens_to_every_event_that_is_sent(self):
        sent = {"resync"}
        for file in ("session.py", "interview.py", "app.py"):
            source = (VOICE / file).read_text(encoding="utf-8")
            sent |= set(re.findall(r'(?:emit|publish)\(\s*"([a-z.]+)"', source))
        self.assertGreaterEqual(len(sent), 19)
        self.assertEqual(set(re.findall(r'"([a-z.]+)"', self.constant("TYPES"))), sent)

    def test_the_page_has_words_for_every_phase_and_every_ending(self):
        self.assertEqual(set(re.findall(r'(\w+): "', self.constant("PHASES"))),
                         set(get_args(Phase)))
        self.assertEqual(set(re.findall(r'(\w+): "', self.constant("ENDINGS"))),
                         set(get_args(CloseReason)) - {"erased"})      # that call has left the page

    def test_the_page_has_words_for_every_refusal(self):
        codes = {"silence", "bad_key", "not_understood", "model_down"}
        for file in (VOICE / "evidence.py", VOICE / "interview.py", ROOT / "ndara" / "engine.py"):
            source = file.read_text(encoding="utf-8")
            codes |= set(re.findall(r'(?:Verdict\(False,|AnswerRejected\(|DeskReply\(False,)\s*'
                                    r'"([a-z_]+)"', source))
        codes -= {"consent_unclear", "already_consented", "not_announced",   # never about an answer
                  "unknown_language"}
        self.assertGreater(len(codes), 18)
        self.assertEqual(set(re.findall(r'(\w+): "', self.constant("REFUSALS"))), codes)

    def test_every_mark_of_a_hidden_word_has_a_name(self):
        marks = set(re.findall(r"\[([A-Z]+)\]", public(
            "Call 4155552671. My name is Ada. Write to ada@example.com, 12 Main Street. "
            + CALL_SID)))
        self.assertEqual(marks, {"TEL", "NOM", "EMAIL", "ADRESSE", "ID"})
        shown = re.search(r"^const HIDDEN = \{(.*?)\};", self.js, re.M).group(1)
        self.assertEqual(set(re.findall(r"([A-Z]+):", shown)), marks)
        self.assertIn("|".join(re.findall(r"([A-Z]+):", shown)), self.js)

    def test_the_short_names_are_those_of_the_questionnaire(self):
        questionnaire = ROOT / "data" / "questionnaires" / "voice" / "food_pulse.json"
        steps = json.loads(questionnaire.read_text(encoding="utf-8"))["steps"]
        codes = {step["id"] for step in steps}
        codes |= {option["code"] for step in steps for option in step.get("options", ())}
        names = set(re.findall(r'(\w+): "', self.constant("NAMES")))
        self.assertTrue(names)
        self.assertLessEqual(names, codes)

    def test_the_figures_that_the_page_reads_exist(self):
        read = set(re.findall(r'(?<!")\b(?:turn|nearest|last|main|t)\??\.([a-z]\w*)', self.js))
        self.assertLessEqual(read, {f.name for f in fields(TurnLatency)} | {"ts"})
        self.assertLessEqual({"total_ms", "speaking_ms", "cache_read_tokens"}, read)


# --------------------------------------------------------------------------
# The script of the page, in Node
# --------------------------------------------------------------------------

STEPS = ("household_size", "main_shop", "ate_less", "cut_first")
SPOKEN = {"ack": ("Okay.", "Thank you."), "reply": ("So four, right?", "It is about you."),
          "question": ("How many people, counting you?", "O\u00f9 faites-vous vos courses ?"),
          "why": ("We ask because prices move.",), "notice": ("Last question.",),
          "filler": ("One moment.",)}


def random_call(rng):
    """A call with every kind of event, in an order that may not make sense."""
    story, said = [started(rng.choice(("en", "fr"))), agreed()], 0
    while said < MAX_LINES - 4:
        step = rng.choice(STEPS)
        text = rng.choice(("Four.", "Yes", "le march\u00e9 \U0001f6d2", None))
        kind = rng.choice(tuple(SPOKEN))
        words = rng.choice(SPOKEN[kind])
        group = rng.choice((
            [asked(step), agent("ack", "Okay."), agent("question", words, step)],
            [agent(kind, rng.choice((words, words, None)), rng.choice((step, None)),
                   **rng.choice(({}, {"language": "en"}, {"language": "fr"})))],
            [caller(text, over=rng.random() < .3)],
            [keys(rng.choice("123*#")) if rng.random() < .8 else keys(None, accepted=False)],
            [interrupted(rng.choice((None, "", "Okay. " + words[:rng.randrange(len(words))],
                                     words[:rng.randrange(len(words))], words)),
                         rng.choice((kind, "question", None)), rng.choice((step, None)))],
            [recorded(step, rng.choice(("4", "5", "")), method=rng.choice(("voice", "dtmf")),
                      flags=rng.choice(([], ["read_back"])))],
            [corrected(step, rng.choice(("4", "")), rng.choice(("5", "6")),
                       dropped=rng.sample(STEPS, rng.randrange(3)))],
            [rejected(step, "conflict", **rng.choice(({}, {"gave_up": True}, {"gave_up": False})))],
            [measured(rng.randrange(1, 3000), path=rng.choice(("llm", "rules", "keypad")))],
            [phase(rng.choice(("interview", "wrap_up")))],
            [("call.language", {"language": rng.choice(("en", "fr"))})],
            [("call.mode", {"mode": rng.choice(("rules", "llm")), "reason": "timeout"})],
            [("question.explained", {"step_id": step})],
        ))
        said += sum(event in ("agent.said", "caller.said", "keypad.input") for event, _ in group)
        story += group
    return story + rng.choice(([], [ended()], [("call.erased", {}), caller("Bye")]))


@unittest.skipUnless(NODE, "Node is not installed")
class TestPageScript(unittest.TestCase):
    def node(self, body, value):
        """The result of `body`, a function of the script of the page (`live`) and of `value`."""
        code = ("const live = require(process.argv[1]);"
                "const value = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
                f"process.stdout.write(JSON.stringify((() => {{ {body} }})()));")
        done = subprocess.run([NODE, "-e", code, str(LIVE_JS)], input=json.dumps(value),
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_page_and_the_server_have_the_same_picture(self):
        """From the first event, and from a snapshot taken in the middle of the calls."""
        cases, expected = [], []
        for seed in range(60):
            rng = random.Random(seed)
            bus = EventBus()
            stories = {ref: random_call(rng) for ref in (CALL, OTHER)}
            snapshots = [{"seq": 0, "calls": []}]
            while any(stories.values()):
                ref = rng.choice([ref for ref, story in stories.items() if story])
                bus.publish(*stories[ref].pop(0), call=ref)
                if rng.random() < .02:
                    snapshots.append(bus.state())
            sent = [json.loads(sse_frame(e).split("data: ", 1)[1]) for e in bus._events]
            for snapshot in snapshots:
                cases.append([json.loads(json.dumps(snapshot)), sent])
                expected.append(json.loads(json.dumps(bus.state())))
        got = self.node("return value.map(([start, events]) => "
                        "events.reduce(live.applyEvent, start));", cases)
        for place, (ours, theirs) in enumerate(zip(expected, got, strict=True)):
            with self.subTest(place):
                self.assertEqual(theirs, ours)

    def test_events_that_are_already_in_the_snapshot_change_nothing(self):
        bus = play(started(), caller("Four."))
        sent = [json.loads(sse_frame(e).split("data: ", 1)[1]) for e in bus._events]
        got = self.node("return value[1].reduce(live.applyEvent, value[0]);",
                        [bus.state(), sent])
        self.assertEqual(got, bus.state())

    def test_same_percentiles_as_the_server(self):
        rng, cases, expected = random.Random(7), [], []
        for size in (0, 1, 2, 37, 40):
            book = LatencyBook()
            cases.append([rng.randrange(200, 3000) for _ in range(size)])
            for total in cases[-1]:
                book.add(TurnLatency(**measured(total)[1]))
            summary = book.summary()["llm"]
            expected.append([summary["p50"], summary["p95"]])
        got = self.node("return value.map((times) => [live.percentile(times, 0.5),"
                        " live.percentile(times, 0.95)]);", cases)
        self.assertEqual(got, expected)

    def test_the_cut_is_never_drawn_inside_a_word(self):
        cases = [["How many people?", "How many peo"], ["How many people?", "How many"],
                 ["How many people?", ""], ["O\u00f9 \u00eates-vous ?", "O\u00f9 \u00eat"],
                 ["Yes.", "Yes"]]
        got = self.node("return value.map(([text, heard]) => "
                        "text.slice(0, live.cutPlace(text, heard)));", cases)
        self.assertEqual(got, ["How many ", "How many", "", "O\u00f9 ", "Yes"])

    def test_the_line_says_whether_one_can_call(self):
        limits = {"active": 1, "max_concurrent": 3, "calls_today": 9, "max_calls_day": 60,
                  "closed": None}
        cases = [{"server": {"status": "disabled"}, "limits": limits},
                 {"server": {"status": "misconfigured"}, "limits": limits},
                 *({"server": {"status": "ready"}, "limits": {**limits, **more}} for more in
                   ({}, {"active": 3}, {"closed": "day_total"}, {"active": 3, "closed": "budget"}))]
        got = self.node("return value.map((state) => live.lineState(state)[0]);", cases)
        self.assertEqual(got, ["shut", "shut", "open", "busy", "shut", "shut"])

    def test_rows_of_the_questionnaire(self):
        steps = [{"step_id": step, "type": "numeric", "text": f"{step}?"} for step in STEPS]
        story = (started(), phase("consent"), agreed(), phase("interview"),
                 recorded("household_size", "4", unit="people"), asked("main_shop"),
                 rejected("main_shop", "conflict"))
        bus = play(*story)
        during = bus.state()["calls"][0]
        play(recorded("main_shop", "Market"), corrected("ate_less", "Yes", "No"),
             phase("closing"), ended("hangup"), bus=bus)
        got = self.node("return value[1].map((call) => live.recordItems(value[0], call)"
                        ".map((row) => [row.state, row.value ?? null]));",
                        [steps, [None, during, bus.state()["calls"][0]]])
        self.assertEqual(got, [
            [["next", None]] * 5,
            [["kept", "agreed"], ["kept", "4 people"], ["open", None], ["next", None],
             ["next", None]],
            [["kept", "agreed"], ["kept", "4 people"], ["kept", "Market"], ["kept", "No"],
             ["none", "not reached"]]])


if __name__ == "__main__":
    unittest.main()
