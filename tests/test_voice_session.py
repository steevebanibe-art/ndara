"""Speech, keypad, response times, and the corners of a call session.

The ordinary course of a call is in test_voice_call.py. Here: what is sent to the voice, what the
caller can be assumed to have heard, and what happens when things go wrong at a bad moment.
"""
from __future__ import annotations

import asyncio
import random
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from voice_fakes import (  # noqa: E402
    FULL_CALL,
    Call,
    FakeClock,
    FakeSocket,
    FakeTimers,
    Gate,
    OfflineModel,
    USAGE,
    VoiceTestCase,
    _reply,
    answer,
    call_block,
    correction,
    declined,
    food_pulse,
    said_to_model,
    says,
    script_of,
    tool,
)

from ndara.voice.config import default_locales  # noqa: E402
from ndara.voice.interview import InterviewDesk  # noqa: E402
from ndara.voice.keypad import KeyAction, KeypadBuffer  # noqa: E402
from ndara.voice.latency import LatencyBook, TurnClock  # noqa: E402
from ndara.voice.protocol import CallerWords  # noqa: E402
from ndara.voice.script import phrase  # noqa: E402
from ndara.voice.session import (  # noqa: E402
    DROPPED_REQUEST,
    AgentSignal,
    CallSession,
    LoopTimers,
    _Stop,
)
from ndara.voice.speech import Speaker, SpeechCleaner, SpeechLedger, clean_text  # noqa: E402
from ndara.voice.tools import ToolRunner  # noqa: E402
from ndara.voice.types import (  # noqa: E402
    CallInfo,
    DeskReply,
    LLMError,
    OpenQuestion,
    RelayClosed,
    ReplyFailed,
    SpeechDelta,
    SpokenItem,
    TimerFired,
    Usage,
)

Q = food_pulse()


def text(step_id: str) -> str:
    return Q.step(step_id).prompt("en")


def short(step_id: str) -> str:
    return Q.step(step_id).prompt_court("en")


# --------------------------------------------------------------------------
# What may be spoken
# --------------------------------------------------------------------------

class Cleaning(unittest.TestCase):
    CASES = {
        "**Hello**, `you`.": "Hello, you.",
        "Sure [laughs] thing": "Sure thing",
        "One <break time='1s'/> two": "One two",
        "See https://example.org/a?b=c now": "See now",
        "Look at www.example.org": "Look at",
        "Good \U0001f642 day": "Good day",
        "line\nbreak_and_more": "line break and more",
        "the whole house": "the whole house",
        "how many? who?": "how many? who?",
        "five < six": "five < six",
        "\U0001f469\u200d\U0001f33e first, 2\ufe0f\u20e3 next": "first, 2 next",
        "http is not a link, ww is a name": "http is not a link, ww is a name",
        "Press w": "Press w",
    }

    def test_what_is_taken_out(self):
        for raw, clean in self.CASES.items():
            with self.subTest(raw):
                self.assertEqual(clean_text(raw), clean)

    def test_a_stream_cut_anywhere_gives_the_same_text(self):
        for raw, clean in self.CASES.items():
            for size in (1, 2, 5):
                with self.subTest(raw, size=size):
                    cleaner = SpeechCleaner()
                    pieces = [cleaner.feed(raw[i:i + size]) for i in range(0, len(raw), size)]
                    self.assertEqual(" ".join("".join([*pieces, cleaner.flush()]).split()), clean)

    def test_a_bracket_that_never_closes_does_not_hold_the_text_for_ever(self):
        cleaner = SpeechCleaner()
        self.assertEqual(cleaner.feed("Yes [and then "), "Yes ")
        self.assertEqual(cleaner.feed("words " * 60), "and then " + "words " * 60)
        self.assertEqual(SpeechCleaner().feed("[abc"), "")

    def test_only_what_may_become_a_link_waits(self):
        for piece, now in (("the truth", "the truth"), ("so h", "so "), ("ww", ""), ("why", "why"),
                           ("a [sigh] word", "a  word"), ("https is", "https is")):
            with self.subTest(piece):
                self.assertEqual(SpeechCleaner().feed(piece), now)


# --------------------------------------------------------------------------
# What was heard
# --------------------------------------------------------------------------

def said(kind: str, words: str, step_id: str | None = None, **flags: Any) -> SpokenItem:
    return SpokenItem(kind, words, step_id=step_id, **flags)  # type: ignore[arg-type]


class Ledger(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.ledger = SpeechLedger(self.clock, chars_per_second=10.0)

    def ask(self, words: str = "Where do you buy most of your food?") -> None:
        self.ledger.new_cycle()
        self.ledger.add(said("ack", "Thank you."))
        self.ledger.add(said("question", words, "main_shop"))

    def test_the_words_played_place_the_cut(self):
        self.ask()
        report = self.ledger.cut("thank you where do you BUY")
        self.assertEqual(report.text, "Thank you. Where do you buy")
        self.assertEqual((report.kind, report.step_id, report.exact),
                         ("question", "main_shop", True))
        self.assertAlmostEqual(report.question_fraction, 16 / 34, places=2)
        self.assertEqual(report.kinds, ("ack", "question"))

    def test_the_voice_may_write_words_in_another_way(self):
        self.ledger.new_cycle()
        self.ledger.add(said("reply", "I'm an A.I. interviewer, not a person."))
        report = self.ledger.cut("I'm an AI interviewer, not")
        self.assertEqual((report.text, report.exact), ("I'm an A.I. interviewer, not", True))

    def test_a_word_or_two_may_differ_or_be_missing(self):
        for sent, played in (("It costs three dollars today", "it costs 3 dollars today"),
                             ("Oh yes we can", "yes we can"), ("Yes we can", "oh yes we can"),
                             ("My A.I. friend", "my ai friend"), ("My AI friend", "my A.I. friend"),
                             ("Well then yes we can", "yes we can"),
                             ("Yes we can", "well then yes we can"),
                             ("So 2 kg of rice", "so two kilos of rice")):
            with self.subTest(sent):
                self.ledger.new_cycle()
                self.ledger.add(said("reply", f"{sent}, and more."))
                report = self.ledger.cut(played)
                self.assertEqual((report.text, report.exact), (sent, True))

    def test_twilio_may_count_from_the_last_talk_cycle(self):
        self.ledger.new_cycle()
        self.ledger.add(said("reply", "I am software.", interruptible=True))
        self.ledger.new_cycle()
        self.ledger.add(said("question", "How many people live here?", "household_size"))
        report = self.ledger.cut("How many people")
        self.assertEqual(report.text, "I am software. How many people")
        self.assertEqual(report.step_id, "household_size")

    def test_without_the_words_the_time_gives_an_estimate(self):
        self.ask()
        self.clock.advance(2.0)                        # 20 characters
        report = self.ledger.cut(None)
        self.assertEqual((report.text, report.exact), ("Thank you. Where do", False))
        self.ask()
        self.clock.advance(2.0)
        self.assertFalse(self.ledger.cut("completely different words here").exact)

    def test_a_cut_before_the_first_word_belongs_to_the_first_sentence(self):
        self.ask()
        report = self.ledger.cut("")
        self.assertEqual((report.text, report.kind), ("", "ack"))
        self.assertEqual(self.ledger.cut("anything").kind, None)    # nothing is being said
        self.ask()
        self.assertEqual(self.ledger.cut("Thank you").kind, "question")      # just after it

    def test_the_best_share_of_a_question_is_kept(self):
        self.ask()
        self.ledger.cut("Thank you. Where do you buy most of your food")
        self.assertEqual(self.ledger.question_fraction("main_shop"), 1.0)
        self.ask()
        self.ledger.cut("Thank you. Where")
        self.assertEqual(self.ledger.question_fraction("main_shop"), 1.0)
        self.ledger.forget("main_shop")
        self.assertEqual(self.ledger.question_fraction("main_shop"), 0.0)
        self.ask()
        self.assertTrue(self.ledger.playing())
        self.ledger.finished()
        self.assertEqual(self.ledger.question_fraction("main_shop"), 1.0)
        self.assertFalse(self.ledger.playing())

    def test_a_replaced_speech_is_counted_until_the_moment_it_stops(self):
        self.ledger.new_cycle()
        self.ledger.add(said("question", "x" * 100, "main_shop", preemptible=True))
        self.clock.advance(3.0)
        self.ledger.new_cycle()
        self.ledger.add(said("notice", "Sorry."))
        self.assertAlmostEqual(self.ledger.question_fraction("main_shop"), 0.3)
        self.assertAlmostEqual(self.ledger.ends_at(), self.clock() + 0.6)

    def test_a_speech_that_cannot_be_replaced_is_played_first(self):
        self.ledger.new_cycle()
        self.ledger.add(said("announcement", "x" * 50, interruptible=False))
        self.ledger.new_cycle()
        self.ledger.add(said("consent", "y" * 50, interruptible=False, preemptible=True))
        self.assertAlmostEqual(self.ledger.ends_at(), self.clock() + 10.0)
        self.clock.advance(1.0)
        self.ledger.new_cycle()                        # the consent text had not begun
        self.ledger.add(said("closing", "z" * 10, interruptible=False))
        self.assertAlmostEqual(self.ledger.ends_at(), self.clock() + 5.0)

    def test_the_last_words_played_tell_that_the_speech_is_over(self):
        self.ask()
        for words in ("Where do you buy most of your food?", "most of your food", "FOOD"):
            with self.subTest(words):
                self.assertTrue(self.ledger.ends_with(words))
        for words in ("Thank you.", "Where do you buy most", "you", "", "of your own food",
                      "Hello. Thank you. Where do you buy most of your food?"):
            with self.subTest(words):
                self.assertFalse(self.ledger.ends_with(words))
        self.ledger.add(said("reply", "Your food?"))
        self.assertFalse(self.ledger.ends_with("your food"))       # which one of the two?
        self.assertTrue(self.ledger.ends_with("food? Your food?"))
        self.ledger.finished()
        self.assertFalse(self.ledger.ends_with("food? Your food?"))


class Talking(VoiceTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sent: list[dict[str, Any]] = []
        self.clock = FakeClock()
        self.ledger = SpeechLedger(self.clock)

        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)

        self.speaker = Speaker(send, self.ledger, locales=default_locales(), language="en")

    async def test_the_items_of_one_speech_are_one_token(self):
        await self.speaker.say([said("ack", "Thank you."), said("notice", " "),
                                said("question", "How many?", "household_size")])
        self.assertEqual(self.sent, [{"type": "text", "token": "Thank you. How many?",
                                      "last": True, "interruptible": True, "preemptible": False}])

    async def test_flags_and_languages_make_separate_cycles(self):
        await self.speaker.say([
            said("announcement", "Hello.", interruptible=False),
            said("announcement", "Tapez neuf.", interruptible=False, language="fr"),
            said("consent", "Do you agree?", interruptible=False, preemptible=True)])
        self.assertEqual([m["token"] for m in self.sent], ["Hello.", "Tapez neuf.",
                                                           "Do you agree?"])
        self.assertEqual([m.get("lang") for m in self.sent], [None, "fr-FR", None])
        self.assertEqual([m["preemptible"] for m in self.sent], [False, False, True])
        self.assertTrue(all(m["last"] for m in self.sent))

    async def test_a_streamed_reply_and_its_tail_are_one_cycle(self):
        for piece in ("I am ", "software. "):
            await self.speaker.stream(piece)
        self.assertTrue(self.speaker.streaming)
        await self.speaker.finish([said("question", "How many?", "household_size")])
        self.assertEqual([m["token"] for m in self.sent], ["I am ", "software. ", "How many?"])
        self.assertEqual([m["last"] for m in self.sent], [False, False, True])
        self.assertEqual([set(m) & {"interruptible", "preemptible"} for m in self.sent][1:],
                         [set(), set()])               # the flags count on the first piece only
        self.assertEqual(self.speaker.spoken, "I am software. ")

    async def test_what_joins_a_reply_cannot_be_replaced_either(self):
        await self.speaker.stream("x" * 14)
        await self.speaker.finish([said("question", "y" * 13, "main_shop", preemptible=True)])
        await self.speaker.say([said("notice", "z" * 14)])
        self.assertAlmostEqual(self.ledger.ends_at(), self.clock() + 3.0, delta=0.1)

    async def test_the_language_changes_during_a_reply(self):
        await self.speaker.stream("Sure. ")
        self.speaker.set_language("fr")
        await self.speaker.stream("Merci.")
        self.assertEqual([(m["token"], m["last"], m.get("interruptible")) for m in self.sent],
                         [("Sure. ", False, True), ("", True, None), ("Merci.", False, True)])

    async def test_a_reply_without_a_final_space_is_separated_from_its_tail(self):
        await self.speaker.stream("I am software.")
        await self.speaker.finish([said("question", "How many?", "household_size")])
        self.assertEqual(self.sent[-1]["token"], " How many?")

    async def test_the_pieces_of_a_reply_keep_their_spaces(self):
        for piece in ("  I am", " software", ".", " Press w"):         # "w" may begin a link
            await self.speaker.stream(piece)
        await self.speaker.finish()
        self.assertEqual([m["token"] for m in self.sent], ["I am", " software", ".", " Press ",
                                                           "w", ""])
        self.assertEqual(self.speaker.spoken, "I am software. Press w")
        self.assertEqual(self.ledger.cut("I am software. Press w").text, self.speaker.spoken)

    async def test_the_goodbye_is_never_joined_to_a_reply(self):
        """A reply can be cut, and a goodbye cannot."""
        await self.speaker.stream("You are welcome.")
        await self.speaker.finish([said("closing", "Goodbye!", interruptible=False)])
        self.assertEqual([(m["token"], m["last"], m.get("interruptible")) for m in self.sent],
                         [("You are welcome.", False, True), ("", True, None),
                          ("Goodbye!", True, False)])

    async def test_one_reply_after_the_other(self):
        for words in ("One moment, please.", "Here it is."):
            await self.speaker.stream(words)
            await self.speaker.finish()
            self.assertFalse(self.speaker.streaming)
            self.assertEqual(self.speaker.spoken, words)
            self.ledger.finished()
        await self.speaker.stream("Something else.")
        self.assertEqual(self.ledger.cut(None).kinds, ("reply",))

    async def test_a_new_text_replaces_one_that_can_be_replaced(self):
        await self.speaker.say([said("question", "x" * 140, "main_shop", preemptible=True)])
        self.clock.advance(1.0)
        await self.speaker.say([said("notice", "y" * 14)])
        self.assertAlmostEqual(self.ledger.ends_at(), self.clock() + 1.0)
        await self.speaker.say([said("notice", "z" * 14)])             # this one waits
        self.assertAlmostEqual(self.ledger.ends_at(), self.clock() + 2.0)

    async def test_after_a_change_only_the_other_language_is_marked(self):
        self.speaker.set_language("fr")
        await self.speaker.say([said("notice", "Bonjour."),
                                said("announcement", "Press nine.", language="en"),
                                said("notice", "Merci.", language="fr")])
        self.assertEqual([m.get("lang") for m in self.sent], [None, "en-US", None])

    async def test_a_streamed_reply_without_a_tail_is_closed_by_an_empty_token(self):
        await self.speaker.stream("Did you say five?")
        await self.speaker.finish()
        self.assertEqual(self.sent[-1], {"type": "text", "token": "", "last": True})
        await self.speaker.abandon()                   # nothing is open any more
        self.assertEqual(len(self.sent), 2)

    async def test_a_cut_reply_is_closed(self):
        await self.speaker.stream("I am ")
        await self.speaker.abandon()
        self.assertEqual(self.sent[-1], {"type": "text", "token": "", "last": True})
        self.assertFalse(self.speaker.streaming)
        await self.speaker.say([said("notice", "Hello.")])
        self.assertEqual(self.sent[-1]["interruptible"], True)     # a new cycle, with its flags

    async def test_a_held_reply_is_sent_later(self):
        self.speaker.hold()
        await self.speaker.stream("So five ")
        await self.speaker.stream("people?")
        self.assertEqual((self.sent, self.speaker.spoken), ([], ""))
        await self.speaker.release()
        self.assertEqual([m["token"] for m in self.sent], ["So five people?"])
        await self.speaker.stream(" Is that right?")
        self.assertEqual(self.sent[-1]["token"], " Is that right?")

    async def test_a_held_reply_that_ends_or_is_dropped(self):
        self.speaker.hold()
        await self.speaker.stream("So five.")
        await self.speaker.finish()
        await self.speaker.stream("One ")
        self.speaker.hold()
        await self.speaker.stream("nobody hears.")
        await self.speaker.abandon()
        await self.speaker.stream("Next.")
        self.assertEqual([m["token"] for m in self.sent], ["So five.", "", "One ", "", "Next."])

    async def test_nothing_speakable_sends_nothing(self):
        for piece in ("\n", " [thinks] ", "**"):
            await self.speaker.stream(piece)
        await self.speaker.finish()
        self.assertEqual(self.sent, [])


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------

def open_question(step_id: str) -> OpenQuestion:
    step = Q.step(step_id)
    return OpenQuestion(
        step_id=step_id, type=step.type, text=step.prompt("en"), short_text=step.prompt("en"),
        options=tuple({"code": o.code, "dtmf": o.dtmf, "label": o.label_for("en")}
                      for o in step.options),
        unit=step.unit, minimum=step.min, maximum=step.max, position=1, total=8)


class Keys(unittest.TestCase):
    def press(self, keys: str, *, phase: str = "interview", step: str | None = None) -> KeyAction:
        buffer = KeypadBuffer()
        question = open_question(step) if step else None
        for key in keys:
            action = buffer.press(key, phase=phase, question=question)  # type: ignore[arg-type]
        self.buffer = buffer
        return action

    def test_what_each_key_means(self):
        cases = [
            ("consent", None, "1", "yes"), ("consent", None, "2", "no"),
            ("consent", None, "9", "language"), ("consent", None, "*", "repeat"),
            ("consent", None, "5", "invalid"), ("wrap_up", None, "1", "yes"),
            ("wrap_up", None, "2", "no"), ("wrap_up", None, "9", "invalid"),
            ("interview", "main_shop", "3", "submit"), ("interview", "main_shop", "#", "skip"),
            ("interview", "main_shop", "*", "repeat"), ("interview", "main_shop", "8", "invalid"),
            ("interview", "ate_less", "2", "submit"), ("interview", "ate_less", "3", "invalid"),
            ("interview", "hardest_food", "#", "skip"),
            ("interview", "hardest_food", "4", "invalid"),
            ("interview", "food_spend_week", "A", "invalid"),
        ]
        for phase, step, key, kind in cases:
            with self.subTest(phase=phase, step=step, key=key):
                self.assertEqual(self.press(key, phase=phase, step=step).kind, kind)

    def test_a_number(self):
        self.assertEqual(self.press("12", step="food_spend_week"), KeyAction("wait", "12"))
        self.assertEqual(self.buffer.pause(), KeyAction("submit", "12"))
        self.assertEqual(self.buffer.pause(), KeyAction("wait"))
        self.assertEqual(self.press("120#", step="food_spend_week"), KeyAction("submit", "120"))
        self.assertEqual(self.press("#", step="food_spend_week"), KeyAction("skip"))
        self.assertEqual(self.press("3000", step="food_spend_week"), KeyAction("submit", "3000"))
        self.assertEqual(self.press("7", step="veg_days"), KeyAction("submit", "7"))

    def test_star_clears_what_was_typed(self):
        self.assertEqual(self.press("12*", step="food_spend_week"), KeyAction("wait"))
        self.assertEqual(self.press("12*5#", step="food_spend_week"), KeyAction("submit", "5"))
        self.press("12", step="food_spend_week")
        self.buffer.clear()
        self.assertEqual(self.buffer.pause(), KeyAction("wait"))

    def test_a_number_without_a_maximum(self):
        question, buffer = replace(open_question("food_spend_week"), maximum=None), KeypadBuffer()
        kinds = [buffer.press("9", phase="interview", question=question).kind for _ in range(6)]
        self.assertEqual(kinds, ["wait"] * 5 + ["submit"])


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------

class ResponseTime(unittest.TestCase):
    def test_the_parts_add_up(self):
        clock = FakeClock()
        turn = TurnClock(3, clock)
        turn.mark("input")
        for point, after in (("request", 0.05), ("first_output", 0.7), ("first_speech", 0.02),
                             ("agent_speaking", 0.2)):
            clock.advance(after)
            turn.mark(point)
        clock.advance(5)
        turn.mark("first_speech")                      # the first mark wins
        reply = _reply([], "end_turn", usage=Usage(100, 20, 800, 100))
        figures = turn.result(path="llm", step_id="veg_days", rounds=1, tool=None, filler=False,
                              reply=reply)
        self.assertEqual((figures.total_ms, figures.server_ms, figures.model_ms,
                          figures.output_ms, figures.speaking_ms), (770, 50, 700, 20, 970))
        self.assertEqual((figures.input_tokens, figures.cache_read_tokens), (1000, 800))

    def test_a_turn_without_a_model_and_a_turn_without_a_word(self):
        clock = FakeClock()
        turn = TurnClock(1, clock)
        turn.mark("input", clock() - 0.01)
        more = {"path": "rules", "step_id": None, "rounds": 0, "tool": None, "filler": False,
                "reply": None}
        self.assertIsNone(turn.result(**more))
        turn.mark("first_speech")
        figures = turn.result(**more)
        self.assertEqual((figures.total_ms, figures.server_ms, figures.model_ms), (10, 10, 0))

    def test_the_book_gives_real_measures(self):
        book = LatencyBook(window=20)
        for n in range(1, 31):                         # only the last twenty count
            clock = FakeClock()
            turn = TurnClock(n, clock)
            turn.mark("input")
            clock.advance(n / 10)
            turn.mark("first_speech")
            book.add(turn.result(path="llm" if n % 2 else "keypad", step_id=None, rounds=1,
                                 tool=None, filler=False, reply=None))
        summary = book.summary()
        self.assertEqual(summary["llm"], {"n": 10, "p50": 1900, "p95": 2900})
        self.assertEqual(summary["rules"], {"n": 0, "p50": None, "p95": None})
        self.assertIsNone(summary["cache_share"])

    def test_the_book_counts_what_makes_a_turn_slow(self):
        book, clock = LatencyBook(), FakeClock()
        for rounds, filler, read in ((1, False, 900), (2, True, 0), (1, True, 700)):
            turn = TurnClock(1, clock)
            turn.mark("input")
            turn.mark("first_speech")
            usage = Usage(input_tokens=100, output_tokens=20, cache_read_tokens=read,
                          cache_write_tokens=900 - read)
            reply = _reply([], "end_turn", usage=usage)
            book.add(turn.result(path="llm", step_id=None, rounds=rounds, tool=None, filler=filler,
                                 reply=replace(reply, fallback=rounds == 2, model="a-model")))
        self.assertEqual((book.summary()["fillers"], book.summary()["second_calls"],
                          book.summary()["fallbacks"], book.summary()["cache_share"]),
                         (2, 1, 1, 0.533))
        # Section 14 of the design: ours, then the two that Twilio publishes.
        self.assertEqual(sorted(book.summary()["targets"].values()), [885, 1100, 1115])
        latest = turn.result(path="llm", step_id=None, rounds=1, tool=None, filler=False,
                             reply=reply)
        self.assertEqual((latest.model, latest.output_tokens), (reply.model, 20))
        self.assertIsNone(latest.speaking_ms)


class RealTimers(VoiceTestCase):
    async def test_a_timer_that_was_started_again_rings_once(self):
        rang: list[TimerFired] = []
        timers = LoopTimers(rang.append)
        timers.start("silence", 0.01)
        timers.start("silence", 0.02)
        timers.start("hold", 0.01)
        timers.cancel("hold")
        timers.cancel("never started")
        await asyncio.sleep(0.08)
        self.assertEqual([e.name for e in rang], ["silence"])
        self.assertFalse(timers.stale(rang[0]))
        timers.start("silence", 60)
        self.assertTrue(timers.stale(rang[0]))         # it rang before the new start
        timers.cancel("silence")
        self.assertTrue(timers.stale(rang[0]))


# --------------------------------------------------------------------------
# A lost connection at a bad moment
# --------------------------------------------------------------------------

class LostDuringTheOpening(VoiceTestCase):
    """A yes counts only after the whole consent text. A new socket has played none of it."""

    async def lose_and_come_back(self, call: Call) -> None:
        await call.wait(6.0)
        call.socket.lose(1006)
        await call.wait(1.0)
        await call.reconnect()
        await call.wait(0.2)
        call._acts()

    async def check_opening_again(self, call: Call) -> None:
        self.assertEqual(call.events("call.consent"), [])
        await call.wait(4.0)
        self.assertTrue(call.last.startswith(Q.prompt("announce", "en")), call.last)
        self.assertTrue(call.last.endswith(Q.prompt("consent_survey", "en")), call.last)
        await call.agree()
        self.assertEqual(call.events("call.consent"), [{"granted": True, "method": "voice"}])

    async def test_a_yes_does_not_count(self):
        async with Call() as call:
            await self.lose_and_come_back(call)
            await call.say_now("Yes.")
            await self.check_opening_again(call)

    async def test_key_one_does_not_count(self):
        async with Call() as call:
            await self.lose_and_come_back(call)
            await call.press("1")
            await self.check_opening_again(call)

    async def test_a_sentence_that_never_comes(self):
        async with Call() as call:
            await self.lose_and_come_back(call)
            call.caller.begin("Um")
            await call.idle()
            await self.check_opening_again(call)

    async def test_a_no_still_counts(self):
        async with Call() as call:
            await self.lose_and_come_back(call)
            self.assertEqual(await call.say_now("No."), Q.prompt("refusal_ack", "en"))
            self.assertEqual((await call.finish()).reason, "refused")

    async def test_two_losses_in_a_row(self):
        async with Call() as call:
            await self.lose_and_come_back(call)
            await self.lose_and_come_back(call)
            await self.check_opening_again(call)


class Reconnections(VoiceTestCase):
    async def test_a_loss_while_the_model_thinks_keeps_the_words(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")],
                        answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            call.socket.lose(1006)
            await call.wait(1.0)
            await call.reconnect()
            await call.wait(1.5)
            self.assertIn("household", call.last)
            await call.say("I said four.")
            words = [b["text"] for b in call.llm.requests[1]["messages"][0]["content"]]
            self.assertEqual(words, ["Four.", "I said four."])
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_a_new_socket_can_come_before_the_loss_is_seen(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.listen()
            old = call.socket
            await call.reconnect()
            self.assertEqual(set(call.timers.due), {"warning", "deadline", "hard_stop", "resume"})
            await call.wait(1.5)
            self.assertEqual(old.closed_with, 1000)
            old.lose(1006)                             # the news come late, and change nothing
            await call.wait(3.0)
            self.assertIsNone(call.end)
            self.assertTrue((await call.say("Four.")).endswith(text("main_shop")))
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_what_twilio_replays_does_not_silence_the_question(self):
        # It replays what happened while the socket was down: here, a noise.
        for replayed in ({"type": "interrupt", "utteranceUntilInterrupt": "How many",
                          "durationUntilInterruptMs": 600},
                         {"type": "prompt", "voicePrompt": "Um", "last": False, "lang": "en-US"},
                         {"type": "prompt", "voicePrompt": "Um.", "last": True, "lang": "en-US"}):
            with self.subTest(replayed["type"], last=replayed.get("last")):
                async with Call(answer("household_size", 4, "four")) as call:
                    await call.agree()
                    call.socket.lose(1006)
                    await call.wait(1.0)
                    await call.reconnect()
                    call.socket.put(replayed)
                    await call.wait(2.6)
                    self.assertEqual(call.last, text("household_size"))
                    await call.say("Four.")
                    self.assertEqual(call.answers(), {"household_size": 4})

    async def test_the_language_is_told_again(self):
        async with Call() as call:
            await call.press("9")
            await call.say("Oui.")
            call.socket.lose(1012)
            await call.wait(1.0)
            await call.reconnect()
            self.assertEqual(call.socket.sent[0]["type"], "language")
            self.assertEqual(call.socket.sent[0]["ttsLanguage"], "fr-FR")

    async def test_a_loss_during_the_goodbye_ends_the_call(self):
        async with Call() as call:
            await call.say("No.")
            await call.wait(1.0)
            call.socket.lose(1006)
            await call.idle()
            self.assertEqual((call.end.reason, call.end.disposition), ("refused", "refusal"))

    async def test_a_new_socket_during_the_goodbye_only_hears_the_end(self):
        async with Call() as call:
            await call.say("No.")
            await call.wait(1.0)
            await call.reconnect()
            self.assertEqual([m["type"] for m in call.socket.sent], ["end"])
            self.assertEqual((await call.finish()).reason, "refused")

    async def test_a_new_socket_that_comes_after_the_end_is_closed(self):
        async with Call() as call:
            late = FakeSocket()
            call.session._post(_Stop("hangup"))
            call.session.attach(late)
            await call.idle()
            self.assertEqual((call.end.reason, late.closed_with), ("hangup", 1000))

    async def test_a_new_socket_gets_the_settings_of_the_old_one(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.reconnect()
            await call.wait(1.5)
            self.assertEqual([m["type"] for m in call.socket.sent], ["config", "text"])
            await call.say("Four.")

    async def test_the_app_speaks_into_a_dead_connection(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.listen()
            await call.wait(2.0)
            call.timers.fire("silence")                # the app speaks before it can know
            call.socket.lose(1006)
            await call.idle()
            self.assertGreater(call.socket.too_late, 0)
            await call.wait(1.0)
            await call.reconnect()
            await call.wait(1.5)
            self.assertEqual(call.last, short("household_size"))
            await call.say("Four.")

    async def test_nobody_is_silent_while_the_connection_is_lost(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.listen()
            call.socket.lose(1006)
            await call.wait(10.0)
            await call.reconnect()
            await call.wait(1.5)
            self.assertEqual((call.last, call.events("answer.rejected")),
                             (short("household_size"), []))
            await call.say("Four.")

    async def test_the_review_goes_on_with_a_new_socket(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            call.socket.lose(1006)
            await call.wait(1.0)
            await call.reconnect()
            await call.wait(1.5)
            self.assertEqual(call.last, "Anything else to change?")
            await call.say("No.")
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_the_time_limit_while_the_connection_is_lost(self):
        async with Call() as call:
            await call.agree()
            call.socket.lose(1006)
            await call.idle()
            call.timers.fire("deadline")
            await call.idle()
            self.assertEqual((call.end.reason, call.end.disposition), ("max_duration", "breakoff"))


# --------------------------------------------------------------------------
# What Twilio may send
# --------------------------------------------------------------------------

class FromTwilio(VoiceTestCase):
    async def test_ten_unreadable_frames_end_the_call(self):
        async with Call() as call:
            for _ in range(9):
                call.socket.put("{not json, but with Four people}")
            call.socket.put({"type": "somethingNew"})  # readable: the count starts again
            for _ in range(9):
                call.socket.put({"type": "dtmf", "digit": "12"})
            await call.idle()
            self.assertIsNone(call.end)
            call.socket.put("[]")
            await call.idle()
            self.assertEqual(call.end.reason, "error")
            self.assertNotIn("Four people", "\n".join(call.log.lines))

    async def test_strange_numbers_do_not_stop_the_reader(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            for value in ("Infinity", "NaN", "-1e999", "1e999", str(10 ** 400)):
                call.socket.put('{"type": "interrupt", "utteranceUntilInterrupt": "", '
                                f'"durationUntilInterruptMs": {value}}}')
            await call.idle()
            await call.wait(3.0)
            await call.say("Four.")
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_an_error_message_is_logged_and_the_call_goes_on(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            call.socket.put({"type": "error", "description": "Warning 64107: Four is invalid"})
            await call.say("Four.")
            self.assertEqual(call.answers(), {"household_size": 4})
            line = next(entry for entry in call.log.lines if "Twilio reports" in entry)
            self.assertIn("64107", line)
            self.assertNotIn("Four", line)

    async def test_the_end_of_the_opening_reported_by_twilio_is_used(self):
        # This voice is faster than the estimate. Without the report, a yes right after the
        # question would come too early, and the caller would be asked twice.
        async with Call(speed=19.0, reports=True) as call:
            said = await call.agree()
            self.assertTrue(said.endswith(text("household_size")), said)

    async def test_the_report_of_a_sentence_before_the_last_one_is_not_the_end(self):
        async with Call(reports=True) as call:
            await call.wait(8.0)                       # two of the three sentences were played
            await call.say_now("Yes.")
            self.assertEqual(call.events("call.consent"), [])

    async def test_a_whole_call_with_reports(self):
        async with Call(*script_of(FULL_CALL), reports=True, speed=16.0) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.say("No.")
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_the_end_of_the_speech_before_is_not_the_end_of_this_one(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.say("Yes.")                     # "Which answer would you like to change?"
            call.socket.put({"type": "info", "name": "agentSpeaking", "value": "off"})
            await call.idle()
            self.assertEqual(call.session.floor, "speaking")
            await call.wait(2.5)
            call.socket.put({"type": "info", "name": "agentSpeaking", "value": "off"})
            await call.idle()
            self.assertEqual(call.session.floor, "listening")

    async def test_the_start_of_the_voice_is_added_to_the_times_when_twilio_gives_it(self):
        async with Call(*script_of(FULL_CALL[:2])) as call:
            await call.agree()
            call.socket.put({"type": "info", "name": "agentSpeaking", "value": True})
            await call.say("There are four of us.")
            self.assertEqual(len(call.events("turn.latency")), 1)
            await call.wait(0.3)
            call.socket.put({"type": "info", "name": "agentSpeaking", "value": "on"})
            await call.idle()
            turn = call.events("turn.latency")[1]
            self.assertEqual((turn["total_ms"], turn["speaking_ms"]), (0, 300))
            call.socket.put({"type": "info", "name": "agentSpeaking", "value": {"odd": 1}})
            call.socket.put({"type": "info", "name": "tokensPlayed", "value": None})
            call.socket.put({"type": "info", "name": "roundTripDelayMs", "value": 80})
            await call.say("At the supermarket.")
            self.assertEqual(len(call.events("turn.latency")), 2)
            await call.listen()
            await call.wait(2.0)                       # not reported this time: no more waiting
            self.assertEqual(len(call.events("turn.latency")), 3)

    async def test_a_pause_of_the_voice_is_not_the_end_of_the_text(self):
        off = {"type": "info", "name": "agentSpeaking", "value": "off"}
        async with Call() as call:
            await call.wait(call.caller.ends_at() - call.clock.now - 2.0)
            call.socket.put(off)                       # two seconds before the end of the question
            await call.idle()
            await call.say_now("Yes.")
            self.assertEqual(call.events("call.consent"), [])
        async with Call() as call:
            await call.wait(call.caller.ends_at() - call.clock.now - 0.8)
            call.socket.put(off)                       # and here, it is the end
            await call.idle()
            self.assertEqual(call.session.floor, "listening")

        async with Call() as call:
            await call.agree()
            await call.wait(call.caller.ends_at() - call.clock.now - 2.0)
            for value, floor in (("perhaps", "speaking"), ("off", "listening")):
                call.socket.put({**off, "value": value})
                await call.idle()
                self.assertEqual(call.session.floor, floor)

    async def test_a_yes_counts_when_the_voice_is_faster_than_the_estimate(self):
        for language, speed, yes in (("en", 16.0, "Yes."), ("en", 19.0, "Yes."),
                                     ("fr", 15.5, "Oui."), ("fr", 19.0, "Oui.")):
            for key, after in ((False, 1.2), (False, 0.3), (True, 1.2), (True, 0.3)):
                with self.subTest(language=language, speed=speed, key=key, after=after):
                    async with Call(language=language, speed=speed, voice_events=True) as call:
                        await call.wait(call.caller.ends_at() - call.clock.now + after)
                        await (call.press("1") if key else call.say_now(yes))
                        await call.wait(0.4)
                        self.assertEqual(call.events("call.consent"), [
                            {"granted": True, "method": "dtmf" if key else "voice"}])
                        self.assertTrue(call.last.endswith(
                            Q.step("household_size").prompt(language)), call.last)
                        if not key:
                            self.assertEqual(call.interview.meta["consent"]["words"], yes)

    async def test_a_yes_counts_with_the_right_pace_in_the_settings(self):
        # Twilio may say nothing about the voice: then the measured pace is what helps.
        async with Call(speed=18.0, paces={"en": 18.0, "fr": 14.0}) as call:
            await call.wait(call.caller.ends_at() - call.clock.now + 0.2)
            said = await call.say_now("Yes.")
            self.assertTrue(said.endswith(text("household_size")), said)

    async def test_a_short_pause_near_the_end_is_not_the_end(self):
        off = {"type": "info", "name": "agentSpeaking", "value": "off"}
        async with Call() as call:
            await call.wait(call.caller.ends_at() - call.clock.now - 3.5)
            call.socket.put(off)
            await call.wait(0.4)
            call.socket.put({**off, "value": "on"})
            await call.wait(1.0)
            self.assertEqual(call.session.floor, "speaking")
            await call.say_now("Yes.")                 # before the question itself
            self.assertEqual(call.events("call.consent"), [])
            await call.listen()
            await call.wait(1.5)
            self.assertTrue(call.last.endswith(phrase("early_answer", "en")), call.last)

    async def test_the_log_tells_how_fast_the_voice_reads(self):
        async with Call(*script_of(FULL_CALL), speed=17.0, voice_events=True) as call:
            await call.agree()
            await call.wait(0.5)                       # the app makes sure that the voice is over
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.say("No.")
            await call.finish()
            line = next(entry for entry in call.log.lines if "characters a second" in entry)
            self.assertIn("the voice reads 17.", line)
            self.assertIn("in English (NDARA_VOICE_PACE_EN)", line)

    async def test_an_interruption_just_after_a_key_is_about_the_question_before(self):
        async with Call(answer("main_shop", "market", "the market")) as call:
            await call.agree()
            await call.wait(1.0)
            asked = await call.press("4#")
            self.assertTrue(asked.endswith(text("main_shop")), asked)
            for played in ("How many people live", ""):
                call.socket.put({"type": "interrupt", "utteranceUntilInterrupt": played,
                                 "durationUntilInterruptMs": 900})
            await call.wait(3.0)
            self.assertEqual(call.last, asked)         # not asked again
            self.assertEqual(call.session.floor, "speaking")
            await call.say("The market.")
            self.assertNotIn("barge_in", call.turns()["main_shop"].flags)

    async def test_an_interruption_with_a_duration_and_no_words(self):
        # Seven seconds were played, whatever the text says: the question was heard.
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "market", "the market")) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(7.0)
            call.caller._stop_all()
            call.socket.put({"type": "interrupt", "utteranceUntilInterrupt": "",
                             "durationUntilInterruptMs": 7000})
            await call.wait(0.8)
            said = await call.say_now("The market.")
            self.assertTrue(said.endswith(text("food_spend_week")), said)
            self.assertFalse(call.events("agent.interrupted")[0]["exact"])

    async def test_what_cannot_be_cut_is_not_cut(self):
        cut = {"type": "interrupt", "utteranceUntilInterrupt": "Hello",
               "durationUntilInterruptMs": 800}
        async with Call() as call:
            await call.wait(2.0)
            call.socket.put(cut)
            await call.wait(3.0)
            await call.say_now("Yes.")                 # still too early
            self.assertEqual(call.events("call.consent"), [])
            await call.listen()
            await call.say("No.")
            call.socket.put(cut)
            await call.idle()
            self.assertEqual(call.events("agent.interrupted"), [])
            self.assertEqual((await call.finish()).reason, "refused")

    async def test_the_end_of_the_goodbye_reported_by_twilio(self):
        async with Call(reports=True, speed=18.0) as call:     # faster than the estimate
            await call.say("No.")
            ends_at = call.caller.ends_at()
            await call.wait(ends_at - call.clock.now + 0.9)
            self.assertIsNone(call.caller.goodbye)     # one second, for the last word
            await call.wait(0.2)
            self.assertEqual(call.caller.goodbye, {"reason": "refused"})

    async def test_a_report_about_the_sentence_before(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            call.socket.put({"type": "interrupt", "durationUntilInterruptMs": 900,
                             "utteranceUntilInterrupt": "How many people live"})
            await call.idle()
            self.assertEqual((call.events("agent.interrupted"), call.session.floor),
                             ([], "speaking"))

    async def test_what_comes_too_late_is_not_read(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            before = len(call.published)
            for event in (AgentSignal(1, SpeechDelta("Too late.")),
                          AgentSignal(1, ReplyFailed("x")),
                          TimerFired("silence"), TimerFired("after_cut")):
                call.session._post(event)
            await call.idle()
            self.assertEqual(len(call.published), before)


# --------------------------------------------------------------------------
# Corners of the conversation
# --------------------------------------------------------------------------

class Corners(VoiceTestCase):
    async def test_a_cut_followed_by_half_a_sentence_brings_the_question_back(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            await call.cough(after=2.0)
            call.caller.begin("I")                     # and the sentence never comes
            await call.wait(3.0)
            self.assertEqual(call.last, text("main_shop"))
            await call.cough(after=2.0)
            call.socket.put({"type": "prompt", "voicePrompt": "", "lang": "en-US", "last": True})
            await call.idle()                          # Twilio heard no words: at once
            self.assertEqual(call.last, text("main_shop"))

    async def test_a_cut_reported_after_the_end_of_the_voice_changes_nothing(self):
        # A voice slower than the estimate: the app was already listening.
        async with Call() as call:
            await call.agree()
            await call.listen()
            await call.wait(2.0)
            self.assertEqual(call.session.floor, "listening")
            call._acts()
            call.socket.put({"type": "interrupt", "utteranceUntilInterrupt": "counting yourself",
                             "durationUntilInterruptMs": 5000})
            await call.wait(4.0)
            self.assertEqual(call.last, "")

    async def test_an_empty_sentence_after_the_end_changes_nothing(self):
        async with Call() as call:
            await call.say("No.")
            while call.caller.goodbye is None:
                call.caller.socket.lose = lambda code: None    # Twilio is slow to hang up
                await call.wait(1.0)
            del call.caller.socket.lose
            call.socket.put({"type": "prompt", "voicePrompt": "", "lang": "en-US", "last": True})
            await call.idle()
            self.assertNotIn("silence", call.timers.due)
            self.assertEqual((await call.finish()).reason, "refused")

    async def test_a_question_during_the_opening_is_answered_even_with_a_yes(self):
        async with Call(says("No, only the text of what you say.")) as call:
            await call.wait(6.0)
            await call.say_now("Is this recorded?")
            await call.wait(3.0)
            await call.say_now("Yes.")
            await call.wait(18.0)
            self.assertIn("No, only the text of what you say.", call.last)
            self.assertIn("do you agree to take part?", call.last)
            self.assertEqual(call.events("call.consent"), [])

    async def test_a_language_change_does_not_shorten_the_consent_text(self):
        # Twilio may finish the English sentence before it begins the French opening.
        async with Call() as call:
            await call.wait(1.0)
            await call.press("9")
            await call.wait(1.0)
            real_end = call.caller.ends_at()
            await call.wait(real_end - call.clock.now - 3.0)
            await call.say_now("Oui.")
            self.assertEqual(call.events("call.consent"), [])

    async def test_no_filler_once_the_reply_has_begun(self):
        gate = Gate()
        async with Call([SpeechDelta("["), gate, SpeechDelta("aside] So five people?"),
                         _reply([{"type": "text", "text": "[aside] So five people?"}],
                                "end_turn")]) as call:
            await call.agree()
            await call.say("My family.")
            await call.wait(2.5)
            gate.open()
            await call.idle()
            self.assertEqual(call.last, "So five people?")

    async def test_a_very_long_reply_stops_at_the_end_of_a_sentence(self):
        sentence = "This is a sentence that goes on for quite some time. "
        async with Call(says(*[sentence] * 20), answer("household_size", 4, "four")) as call:
            await call.agree()
            said = await call.say("Tell me everything.")
            reply = said.removesuffix(short("household_size")).strip()
            self.assertTrue(reply.endswith("time."), reply[-40:])
            self.assertLess(len(reply), 500)
            await call.say("Four.")
            self.assertIn("only its beginning was spoken", said_to_model(call.llm.requests[1]))

    async def test_a_second_tool_call_is_refused_not_run(self):
        both = _reply([call_block("record_answer", step_id="household_size", answer="4",
                                  heard="four"),
                       call_block("record_answer", step_id="main_shop", answer="market",
                                  heard="four")], "tool_use")
        async with Call([both], answer("main_shop", "market", "market")) as call:
            await call.agree()
            await call.say("Four.")
            self.assertEqual(call.answers(), {"household_size": 4})
            await call.say("Market.")
            results = call.llm.requests[1]["messages"][-2 if call.llm.requests[1]["messages"][-1][
                "role"] == "system" else -1]["content"][:2]
            self.assertEqual([r.get("is_error", False) for r in results], [False, True])

    async def test_the_words_of_the_model_are_not_shown_when_they_are_private(self):
        async with Call(says("I am software."), answer("household_size", 4, "four"),
                        public_words=False) as call:
            await call.agree()
            await call.say("Who are you?")
            await call.cut_in("Four.", after=0.5)
            self.assertTrue(all(e["text"] is None for e in call.events("caller.said")))
            shown = [e for e in call.events("agent.said") if e["kind"] in ("reply", "ack")]
            self.assertTrue(shown and all(e["text"] is None for e in shown))
            self.assertIsNone(call.events("agent.interrupted")[0]["heard"])
            await call.cough(after=2.0)
            await call.wait(3.0)                       # the question again, and nothing else:
            await call.cough(after=2.0)                # the words of the survey are not private
            self.assertTrue(text("main_shop").startswith(
                call.events("agent.interrupted")[-1]["heard"]))
            self.assertIn(text("main_shop"), [e["text"] for e in call.events("agent.said")])

    async def test_a_phone_number_said_aloud_is_not_shown(self):
        async with Call(says("I cannot take that down.")) as call:
            await call.agree()
            await call.say("Call me back at 202 555 0187, please.")
            self.assertNotIn("0187", str(call.events("caller.said")))
            self.assertIn("I cannot take that down.",
                          [e["text"] for e in call.events("agent.said")])
            self.assertNotIn("0187", str([tuple(r) for r in call.store.conn.execute(
                "SELECT raw_text FROM turns").fetchall()]))

    async def test_the_time_to_answer_is_stored(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            asked = call.clock.now
            await call.say("Four.")
            turn = call.turns()["household_size"]
            self.assertAlmostEqual(turn.duration_ms, (call.clock.now - asked) * 1000, delta=2)
            self.assertIsNotNone(turn.asked_at)

    async def test_the_fast_path_takes_plain_answers_without_the_model(self):
        async with Call(answer("food_spend_week", 90, "ninety or so, maybe a bit under"),
                        fast_path="exact") as call:
            await call.agree()
            await call.say("Four.")
            await call.say("Supermarket.")
            self.assertEqual(call.llm.requests, [])
            await call.say("Oh, ninety or so, maybe a bit under, it depends on the week.")
            self.assertEqual(len(call.llm.requests), 1)
            self.assertIn("Recorded: main_shop = supermarket.",
                          said_to_model(call.llm.requests[0]))
            self.assertEqual(call.answers(), {"household_size": 4, "main_shop": "supermarket",
                                              "food_spend_week": 90})

    async def test_every_request_is_paid_for_even_a_failed_one(self):
        lost = _reply([{"type": "text", "text": "Cut at the li"}], "max_tokens",
                      usage=Usage(10, 1500, 0, 0))
        async with Call([lost]) as call:
            await call.agree()
            await call.say("Well, what is this?")
            self.assertEqual(sum(u.output_tokens for u in call.usage), 1500)

    async def test_a_request_that_is_dropped_is_paid_for_too(self):
        """Otherwise a radio in the background could spend without a limit."""
        ready, rest = Usage(10, 20, 30, 40), answer("household_size", 5, "five")
        held = _reply([call_block("record_answer", step_id="household_size", answer="4",
                                  heard="four")], "tool_use", usage=ready)
        for late, paid in ((False, DROPPED_REQUEST), (True, ready)):
            with self.subTest(late=late):              # late: the reply was there, not used yet
                gate = Gate()
                async with Call([gate, held], rest) as call:
                    await call.agree()
                    await call.say("Four.")
                    call.caller.begin("No")
                    await call.idle()
                    if late:
                        gate.open()
                        await call.idle()
                    await call.say_now("No, five.")
                    self.assertEqual(call.answers(), {"household_size": 5})
                    self.assertEqual(call.usage, [paid, USAGE])
                    call.caller.hang_up()
                    await call.idle()
                    self.assertEqual(call.end.usage, paid + USAGE)

    async def test_a_word_during_the_opening(self):
        async with Call() as call:                     # "Hello?" is not a question
            await call.wait(6.0)
            await call.say_now("Hello?")
            await call.listen()
            await call.wait(3.0)
            self.assertEqual((call.last, call.llm.requests), ("", []))

        async with Call(answer("household_size", 4, "quatre")) as call:
            await call.wait(6.0)
            said = await call.say_now("Français, s'il vous plaît.")
            self.assertTrue(said.startswith(Q.prompt("announce", "fr")), said)
            self.assertEqual((call.events("call.language"), call.llm.requests),
                             ([{"language": "fr"}], []))
            await call.say("Oui.")
            await call.say("Quatre.")
            self.assertIn("The call goes on in fr.", said_to_model(call.llm.requests[0]))

        async with Call() as call:
            await call.wait(6.0)
            self.assertIn("Your answers are deleted.", await call.say_now("Delete my answers."))
            self.assertEqual((await call.finish()).reason, "erased")

    async def test_the_rest_of_the_opening_is_not_a_response_time(self):
        for words, times in (("Yes.", []), ("Hello?", []), ("No.", [0])):
            with self.subTest(words=words):
                async with Call() as call:
                    await call.wait(6.0)
                    await call.say_now(words)
                    await call.listen()
                    await call.wait(3.0)
                    self.assertEqual([t["total_ms"] for t in call.events("turn.latency")], times)

    async def test_a_yes_that_the_engine_does_not_accept(self):
        async with Call() as call:
            refused = DeskReply(False, "not_announced")
            with mock.patch.object(call.desk, "record_consent", return_value=refused):
                said = await call.agree()
            self.assertTrue(said.startswith(Q.prompt("announce", "en")), said)
            self.assertTrue((await call.agree()).endswith(text("household_size")))

    async def test_another_language_before_the_consent_needs_no_model(self):
        async with Call() as call:
            said = await call.say("En français, s'il vous plaît.")
            self.assertTrue(said.startswith(Q.prompt("announce", "fr")), said)
            self.assertTrue(said.endswith(Q.prompt("consent_survey", "fr")), said)

    async def test_a_yes_to_a_question_of_the_model_is_not_the_consent(self):
        async with Call(says("Would you like to know more?"),
                        says("It is about the cost of food.")) as call:
            await call.say("What is it for?")
            said = await call.say("Yes.")
            self.assertIn("do you agree to take part?", said)
            self.assertEqual(call.events("call.consent"), [])

    async def test_a_short_yes_after_the_question_gets_a_reply(self):
        for language, words in (("en", ("Yes.", "Okay.", "Right.")), ("fr", ("Oui.", "D'accord."))):
            for said in words:
                with self.subTest(said):
                    async with Call(says("Sorry, how many?"), language=language) as call:
                        await call.agree() if language == "en" else await call.say("Oui.")
                        await call.listen()
                        await call.wait(0.6)
                        self.assertIn("how many?", await call.say_now(said))

    async def test_the_same_words_over_the_question_are_ignored(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "market", "the market")) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(2.0)
            call._acts()                               # Twilio should have dropped it, and did not
            call.socket.put({"type": "prompt", "voicePrompt": "Okay.", "lang": "en-US",
                             "last": True})
            await call.idle()
            self.assertEqual((call.last, call.session.floor), ("", "speaking"))
            await call.say("The market.")
            self.assertEqual(call.answers()["main_shop"], "market")

    async def test_yes_to_are_you_still_there(self):
        for language, words in (("en", ("Yes.", "Yes, I'm here.", "Yeah, sorry.")),
                                ("fr", ("Oui.", "Oui, je suis là."))):
            for said in words:
                with self.subTest(said):
                    async with Call(language=language) as call:
                        await call.say("Yes." if language == "en" else "Oui.")
                        await call.listen()
                        await call.wait(8.2)
                        question = Q.step("household_size").prompt_court(language)
                        self.assertTrue(call.last.endswith(
                            f"{phrase('still_there', language)} {question}"), call.last)
                        self.assertEqual(await call.say(said),
                                         f"{phrase('glad', language)} {question}")
                        rejected = [e["reason"] for e in call.events("answer.rejected")]
                        self.assertEqual(rejected, ["silence"])        # nothing more is counted

    async def test_an_answer_to_are_you_still_there(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.listen()
            await call.wait(8.2)
            said = await call.say("Yes, four.")
            self.assertTrue(said.endswith(text("main_shop")), said)

    async def test_a_silence_before_a_yes_or_no_question_is_not_answered_by_a_yes(self):
        # "Are you still there?" would make a trap of it: the app says something else.
        async with Call(*script_of(FULL_CALL[:4]), answer("ate_less", "yes", "yes")) as call:
            await call.agree()
            for words, _ in FULL_CALL[:4]:
                await call.say(words)
            await call.listen()
            await call.wait(8.2)
            self.assertTrue(call.last.endswith(f"{phrase('not_heard', 'en')} "
                                               f"{short('ate_less')}"), call.last)
            await call.say("Yes.")
            self.assertEqual(call.answers()["ate_less"], "yes")

    async def test_let_me_see(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "market", "the market")) as call:
            await call.agree()
            await call.say("Um, let me see.")          # no reply: they are thinking
            await call.wait(6.0)
            self.assertEqual(call.last, "")
            await call.say_now("Four.")
            self.assertEqual(await call.cut_in("Let me think.", after=6.5), "")
            await call.wait(2.0)
            await call.say_now("The market.")
            self.assertEqual(call.answers(), {"household_size": 4, "main_shop": "market"})
            self.assertIn("barge_in", call.turns()["main_shop"].flags)
            self.assertEqual(len(call.llm.requests), 2)

    async def test_an_okay_that_has_cut_the_question_brings_it_back(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            self.assertEqual(await call.cut_in("Mm-hmm.", after=2.0), text("main_shop"))
            self.assertEqual(len(call.llm.requests), 1)

    async def test_a_noise_after_a_reply_that_was_heard_changes_nothing(self):
        async with Call(says("I am software."), answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Who are you?")
            await call.cough(after=0.5)                # the end of the reply is lost
            await call.wait(3.0)
            self.assertEqual(call.last, short("household_size"))
            await call.listen()
            await call.wait(1.5)
            call._acts()
            call.socket.put({"type": "interrupt", "utteranceUntilInterrupt": "yourself",
                             "durationUntilInterruptMs": 3000})
            await call.wait(4.0)
            self.assertEqual(call.last, "")
            await call.say("Four.")

    async def test_nobody_is_asked_whether_they_are_there_while_they_speak(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.listen()
            call._acts()
            await call.wait(7.5)                       # the silence ends at 8.1
            call.caller.begin("Well")
            await call.wait(2.0)
            self.assertEqual(call.last, "")
            await call.say_now("Well, four.")
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_words_that_come_with_the_question_do_not_answer_it(self):
        async with Call(answer("household_size", 4, "four"),
                        *[answer("main_shop", "market", "the market")] * 2) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(0.5)
            call._acts()                               # said before: nothing was interrupted
            call.socket.put({"type": "prompt", "voicePrompt": "We go to the market.",
                             "lang": "en-US", "last": True})
            await call.idle()
            self.assertEqual(call.last, f"Let me finish the question. {text('main_shop')}")
            self.assertIsNotNone(call.caller.cycles[-2].cut_at)        # it is not asked twice
            call.caller.speed = 32.0                   # much faster than the estimate
            await call.say("The market.")
            self.assertEqual(call.answers()["main_shop"], "market")

    async def test_a_yes_over_a_number_that_was_not_heard_confirms_nothing(self):
        family = answer("household_size", 5, "me, my wife and three kids")
        async with Call(says("So in your home that makes five people?"), family,
                        says("Is it five people?"), family) as call:
            await call.agree()
            await call.say("Me, my wife and three kids.")
            await call.cut_in("Yes.", after=0.8)       # "So in your"
            self.assertEqual(call.answers(), {})
            await call.say("Yes.")
            self.assertEqual(call.answers(), {"household_size": 5})

    async def test_a_yes_to_a_statement_confirms_nothing(self):
        family = answer("household_size", 5, "me, my wife and three kids")
        async with Call(says("That makes five people."), family, says("Is it five people?"),
                        family) as call:
            await call.agree()
            await call.say("Me, my wife and three kids.")      # the question follows
            await call.say("Yes, that's right.")
            self.assertEqual(call.answers(), {})
            await call.say("Yes.")
            self.assertEqual(call.answers(), {"household_size": 5})

    async def test_a_few_words_then_a_call_that_is_refused(self):
        wrong = tool("record_answer", spoken="All right.", step_id="household_size", answer="9",
                     heard="nine of us")
        wrong[-1] = replace(wrong[-1], fallback=True)
        async with Call(wrong, answer("household_size", 4, "four of us")) as call:
            await call.agree()
            said = await call.say("Four of us.")
            self.assertTrue(said.startswith("All right. "), said)
            self.assertTrue(said.endswith(text("main_shop")), said)
            self.assertIsNone(call.caller.cycles[-2].cut_at)   # the words are said to the end
            turn = call.events("turn.latency")[-1]
            self.assertEqual((turn["rounds"], turn["fallback"]), (2, True))

    async def test_a_few_words_then_another_language(self):
        async with Call(tool("switch_language", spoken="Of course.", language="fr"),
                        answer("household_size", 4, "quatre")) as call:
            await call.agree()
            asked = call.clock.now
            said = await call.say("My French is better than my English, you know.")
            self.assertTrue(said.startswith("Of course."), said)
            self.assertTrue(said.endswith(Q.step("household_size").prompt("fr")), said)
            await call.say("Quatre.")                  # the time runs from the first question
            self.assertAlmostEqual(call.turns()["household_size"].duration_ms,
                                   (call.clock.now - asked) * 1000, delta=2)

    async def test_too_many_words(self):
        async with Call(says("That is a lot.")) as call:
            await call.agree()
            await call.say("four " * 1000)
            words = call.llm.requests[0]["messages"][0]["content"][-1]["text"]
            self.assertEqual((len(words), words[:9]), (1000, "four four"))

    async def test_a_question_that_leads_nowhere_is_left(self):
        refused = answer("household_size", 9, "nine")  # a refusal is not progress
        for turn in ([says("Hmm, I see.")], [refused, says("Hmm, I see.")]):
            async with Call(*turn * 7) as call:
                await call.agree()
                for _ in range(6):
                    self.assertIn("household", await call.say("Blah blah."))
                said = await call.say("Blah blah.")
                self.assertTrue(said.endswith(f"No problem. {text('main_shop')}"), said)
                self.assertTrue(call.events("answer.rejected")[-1]["gave_up"])

    async def test_the_last_question_is_left(self):
        async with Call(*script_of(FULL_CALL[:-1]), *[says("Hmm, I see.")] * 7) as call:
            await call.agree()
            for words, _ in FULL_CALL[:-1]:
                await call.say(words)
            for _ in range(7):
                said = await call.say("Blah blah?")
            self.assertTrue(said.endswith(f"No problem. {phrase('anything_to_change', 'en')}"),
                            said)
            await call.say("No.")
            self.assertEqual((await call.finish()).disposition, "complete")



class WhileTheModelThinks(VoiceTestCase):
    async def test_where_the_time_goes(self):
        first, rest = Gate(), Gate()
        async with Call([first, SpeechDelta("["), rest,
                         *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            for gate, seconds in ((first, 0.7), (rest, 0.4)):
                await call.wait(seconds)
                gate.open()
                await call.idle()
            turn = call.events("turn.latency")[-1]
            parts = ("total", "server", "model", "output")
            self.assertEqual([turn[f"{part}_ms"] for part in parts], [1100, 0, 700, 400])

    async def test_a_noise_gives_the_model_no_more_time(self):
        # The app waits 2.5 s for the words that may follow a noise, and then speaks at once.
        for noise_at, first_sound in ((0.5, 3.0), (1.7, 4.2)):
            with self.subTest(noise_at=noise_at):
                gate = Gate()
                async with Call([gate, *answer("household_size", 4, "four")]) as call:
                    await call.agree()
                    await call.say("Four.")
                    await call.wait(noise_at)
                    call.caller.begin("Um")
                    await call.wait(first_sound - noise_at - 0.1)
                    self.assertEqual(call.last, "")
                    await call.wait(0.2)
                    self.assertEqual(call.last, "One moment.")

    async def test_a_second_request_gets_no_more_time(self):
        first, second = Gate(), Gate()
        wrong = answer("household_size", 9, "nine of us")
        async with Call([first, *wrong], [second, *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(1.6)
            first.open()                               # refused: the model is asked again
            await call.idle()
            self.assertEqual((len(call.llm.requests), call.last), (2, ""))
            await call.wait(0.3)                       # 1.9 s after the caller's last word
            self.assertEqual(call.last, "One moment.")

    async def test_a_very_slow_model(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(2.0)
            self.assertEqual(call.last, "One moment.")
            await call.wait(15.0)                      # once is enough, and nobody is silent
            self.assertEqual(call.last, "One moment.")
            gate.open()
            await call.idle()
            self.assertTrue(call.last.endswith(text("main_shop")))

    async def test_the_filler_is_said_to_its_end(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(1.9)
            gate.open()
            await call.idle()
            self.assertTrue(call.last.startswith("One moment. "), call.last)
            self.assertTrue(call.last.endswith(text("main_shop")), call.last)
            self.assertIsNone(call.caller.cycles[-2].cut_at)

    async def test_no_filler_when_it_is_turned_off(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")], filler_ms=0) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(5.0)
            self.assertEqual(call.last, "")
            gate.open()

    async def test_a_noise_over_one_moment_holds_the_answer(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(1.8)
            await call.cough(after=0.2)
            gate.open()
            await call.wait(2.4)
            self.assertEqual(call.last, "")
            await call.wait(0.2)
            self.assertTrue(call.last.endswith(text("main_shop")))

    async def test_a_noise_holds_the_reply_for_a_moment(self):
        begin, rest = Gate(), Gate()
        async with Call(says(begin, "I am software, ", rest, "not a person.")) as call:
            await call.agree()
            await call.say("Who are you?")
            call.caller.begin("Uh")
            await call.idle()
            begin.open()
            await call.wait(2.4)
            self.assertEqual(call.last, "")
            await call.wait(0.2)
            self.assertEqual((call.last, call.session.floor), ("I am software,", "speaking"))
            rest.open()
            await call.idle()
            self.assertEqual(call.last, f"I am software, not a person. {short('household_size')}")

    async def test_a_reply_that_was_held_is_not_said_when_they_go_on(self):
        begin = Gate()
        async with Call(says(begin, "I am software, ", Gate(), "not a person."),
                        answer("household_size", 4, "four of us")) as call:
            await call.agree()
            await call.say("Who are you?")
            call.caller.begin("And there")
            await call.idle()
            begin.open()
            await call.idle()
            self.assertTrue((await call.say_now("And there are four of us.")).endswith(
                text("main_shop")))
            self.assertNotIn("software", str(call.events("agent.said")))
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_words_in_the_middle_of_a_reply_that_is_slow_to_come(self):
        async with Call(says("I am software, ", Gate(), "not a person."),
                        answer("household_size", 4, "four of us")) as call:
            await call.agree()
            await call.say("Who are you?")
            await call.say("Okay. Four of us.")        # nothing was being said: no interruption
            self.assertEqual(call.llm.dropped, 1)
            request = call.llm.requests[1]
            self.assertEqual(request["messages"][2]["content"],
                             [{"type": "text", "text": "I am software,"}])
            self.assertIn("They heard only these words of it.", said_to_model(request))

    async def test_a_reply_that_was_dropped_too_late_is_heard_all_the_same(self):
        # The caller goes on before the voice has started. Nothing is cut, so Twilio plays what it
        # has received, and only then what comes next.
        async with Call(says("So that makes three people in your home, ", Gate(), "right?"),
                        answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("My wife and our two kids.")
            call.socket.put({"type": "prompt", "voicePrompt": "And me, so four.", "last": True,
                             "lang": "en-US"})
            await call.idle()
            begun, then = call.caller.cycles[-2:]
            self.assertEqual((begun.text.strip(), begun.cut_at),
                             ("So that makes three people in your home,", None))
            self.assertAlmostEqual(then.starts_at, begun.ends_at)
            request = call.llm.requests[1]
            self.assertEqual(request["messages"][2],
                             {"role": "assistant", "content": [{"type": "text", "text":
                              "So that makes three people in your home,"}]})
            self.assertNotIn("three people", said_to_model(request))
            self.assertEqual(call.events("agent.interrupted"), [])
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_words_over_one_moment(self):
        async with Call([Gate()], answer("household_size", 5, "five")) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(2.0)
            await call.cut_in("No, five.", after=0.1)
            self.assertEqual((call.llm.dropped, call.answers()), (1, {"household_size": 5}))

    async def test_the_time_limit(self):
        async with Call([Gate()]) as call:
            await call.agree()
            await call.say("Four.")
            call.timers.fire("deadline")
            await call.idle()
            self.assertEqual(call.llm.dropped, 1)
            self.assertEqual((await call.finish()).reason, "max_duration")

    async def test_a_client_that_gives_the_whole_reply_at_once(self):
        whole = _reply([{"type": "text", "text": "I am software."}], "end_turn")
        async with Call([whole]) as call:
            await call.agree()
            self.assertEqual(await call.say("Who are you?"),
                             f"I am software. {short('household_size')}")

    async def test_a_long_reply_without_a_full_stop(self):
        async with Call(says("so many words " * 100), says("Yes. " * 80, "Is it four?"),
                        says("All right.")) as call:
            await call.agree()
            said = await call.say("Tell me everything.")
            self.assertTrue(400 < len(said.removesuffix(short("household_size"))) < 430, len(said))
            self.assertTrue(said.endswith(short("household_size")))
            said = await call.say("And then?")         # the next one has its own limit
            self.assertTrue(said.endswith("Yes. Is it four?"), said)
            await call.say("It is.")
            self.assertIn("too long for the phone", said_to_model(call.llm.requests[1]))
            self.assertNotIn("too long for the phone", said_to_model(call.llm.requests[2]))

    async def test_an_unexpected_error_of_the_client_is_a_failed_request(self):
        async with Call([RuntimeError("four people at home")], expect_errors=True) as call:
            await call.agree()
            self.assertTrue((await call.say("Four.")).endswith(text("main_shop")))
            line, = (entry for entry in call.log.lines if "unexpected" in entry)
            self.assertIn("RuntimeError", line)
            self.assertNotIn("four people", line)


class TheEnd(VoiceTestCase):
    """The review of the answers, and the goodbye."""

    async def last_question(self, call: Call) -> str:
        await call.agree()
        for words, _ in FULL_CALL:
            said = await call.say(words)
        return said

    async def test_the_keys_of_the_review(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await self.last_question(call)
            self.assertEqual(await call.press("1"), "Which answer would you like to change?")
            await call.listen()
            await call.wait(7.5)                       # they are thinking: more time than usual
            self.assertEqual(call.last, "Which answer would you like to change?")
            await call.wait(1.0)
            self.assertTrue(call.last.endswith(" Anything else to change?"), call.last)
            self.assertEqual(await call.press("2"), Q.prompt("thanks", "en"))

    async def test_a_correction_that_the_model_cannot_quote(self):
        wrong = correction("household_size", 9, "we are nine")
        async with Call(*script_of(FULL_CALL), wrong, wrong) as call:
            await self.last_question(call)
            said = await call.say("Well, the people at home.")
            self.assertEqual(said, f"{phrase('not_understood', 'en')} Anything else to change?")
            self.assertEqual(call.answers()["household_size"], 4)

    async def test_the_last_minute_during_the_review(self):
        async with Call(*script_of(FULL_CALL), says("Which one?")) as call:
            await self.last_question(call)
            call.timers.fire("warning")
            await call.say("Hmm, one of them, perhaps.")
            told = said_to_model(call.llm.requests[-1])
            self.assertIn("Less than a minute is left.", told)
            self.assertNotIn("There will be no final review", told)

    async def test_there_is_no_review_in_the_last_minute(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL[:-2]:
                await call.say(words)
            await call.listen()
            call.timers.fire("warning")
            await call.idle()
            said = [await call.say(words) for words, _ in FULL_CALL[-2:]]
            self.assertIn("We have less than a minute left.", said[0])
            self.assertTrue(said[1].endswith(Q.prompt("thanks", "en")), said[1])
            self.assertNotIn("less than a minute", said[1])
            self.assertIn("Less than a minute is left. There will be no final review.",
                          said_to_model(call.llm.requests[-2]))

    async def test_the_time_left_is_said_once(self):
        async with Call(*script_of(FULL_CALL[:2])) as call:
            await call.agree()
            await call.listen()
            call.timers.fire("warning")
            for words, _ in FULL_CALL[:2]:
                await call.say(words)
            self.assertEqual(str(call.events("agent.said")).count("less than a minute"), 1)

    async def test_thank_you_and_goodbye(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await self.last_question(call)
            await call.say("No.")
            self.assertEqual(set(call.timers.due), {"playback", "hard_stop"})  # and nothing else
            await call.wait(1.0)
            self.assertEqual(await call.say_now("Thank you, goodbye!"), "")
            self.assertEqual(await call.press("1"), "")
            self.assertEqual((await call.finish()).disposition, "complete")
            self.assertEqual(len(call.answers()), 8)

    async def test_a_hang_up_that_the_webhook_reports_first(self):
        async with Call() as call:
            await call.say("No.")
            await call.session.stop("hangup")
            await call.idle()
            self.assertEqual((call.end.reason, call.end.disposition), ("refused", "refusal"))

    async def test_delete_my_answers_after_the_last_word(self):
        async with Call(answer("household_size", 4, "four")) as call:
            call.caller._end = lambda message: setattr(call.caller, "goodbye", message)
            await call.agree()                         # Twilio is slow to hang up
            await call.say("Four.")
            await call.say("Stop.")
            while call.caller.goodbye is None:
                await call.wait(0.5)
            await call.say_now("Delete my answers.")   # nothing can be said any more
            self.assertEqual((await call.finish()).reason, "erased")
            self.assertEqual(call.answers(), {})


    async def test_delete_my_answers_again_and_again(self):
        # Each repeat used to start another goodbye, and to stop every timer.
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            began = call.clock.now
            self.assertEqual(await call.say("Delete my answers."), phrase("erased", "en"))
            for _ in range(20):
                await call.wait(1.5)
                if call.end is not None:
                    break
                self.assertEqual(await call.say_now("Delete my answers."), "")
            self.assertEqual(call.end.reason, "erased")
            self.assertLess(call.clock.now - began, 30)

    async def test_the_call_ends_whatever_happens(self):
        # The time limit rings, and the goodbye never ends: a last timer does not depend on it.
        async with Call(max_call_s=90) as call:
            await call.agree()
            for _ in range(200):
                await call.wait(1.0)
                if call.end is not None:
                    break
                if call.session.phase == "closing":
                    call.session._arm("playback", 30.0)
            self.assertEqual((call.end.reason, call.end.duration_s), ("silence", 150.0))
            self.assertEqual(call.caller.goodbye, {"reason": "max_duration"})


class MoreKeys(VoiceTestCase):
    async def test_a_number_that_was_cleared(self):
        async with Call() as call:
            await call.agree()
            await call.press("1")
            await call.press("*")
            await call.wait(6.9)
            self.assertEqual(call.last, "")
            await call.wait(0.2)
            self.assertIn("Are you still there?", call.last)
            self.assertEqual(call.answers(), {})

    async def test_a_key_starts_the_count_of_silences_again(self):
        async with Call() as call:
            await call.agree()
            for _ in range(2):
                await call.listen()
                await call.wait(8.2)
            await call.press("*")
            await call.listen()
            await call.wait(8.2)
            self.assertIn("household", call.last)
            self.assertEqual(call.session.phase, "interview")

    async def test_nine_goes_back_to_english(self):
        async with Call(language="fr") as call:
            await call.listen()
            self.assertIn(Q.prompt("announce", "en"), await call.press("9"))

    async def test_nine_in_a_survey_with_one_language(self):
        call = Call(says("Sorry, only English."))
        call.q.languages = ["en"]
        async with call:
            self.assertEqual(len(call.caller.cycles), 2)       # nobody is told to press nine
            await call.wait(5.0)
            self.assertEqual(await call.press("9"), "")
            self.assertEqual(call.events("keypad.input"), [{"digits": "9", "accepted": False}])
            await call.listen()
            self.assertIn("press one for yes", await call.press("9"))
            self.assertIn("only English", await call.say("Français, s'il vous plaît."))
            self.assertEqual(call.events("call.language"), [])


class WithoutTheModel(VoiceTestCase):
    async def test_there_is_no_final_review(self):
        async with Call(with_model=False) as call:
            await call.agree()
            for words in ("Four.", "Supermarket.", "Ninety.", "More.", "No.", "Three."):
                await call.say(words)
            said = await call.say("Coffee.")
            self.assertTrue(said.endswith(Q.prompt("thanks", "en")), said)
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_a_question_and_a_yes_during_the_opening(self):
        async with Call(with_model=False) as call:
            await call.wait(6.0)
            await call.say_now("Is this recorded?")    # nobody can answer
            await call.wait(3.0)
            await call.say_now("Yes.")
            await call.listen()
            await call.wait(2.0)
            self.assertTrue(call.last.endswith(phrase("early_answer", "en")), call.last)

    async def test_no_clear_agreement(self):
        async with Call(with_model=False) as call:
            for _ in range(2):
                self.assertEqual(await call.say("What is this about?"),
                                 phrase("consent_how", "en"))
            self.assertEqual(await call.say("What is this about?"),
                             phrase("goodbye_unclear", "en"))
            self.assertEqual((await call.finish()).disposition, "breakoff")

    async def test_another_language_in_the_review_when_the_model_fails(self):
        for failures in (1, 2):
            with self.subTest(failures=failures):
                down = [LLMError("overloaded")]
                script = [*script_of(FULL_CALL[:7]), *down * (failures - 1),
                          *script_of(FULL_CALL[7:]), *down]
                async with Call(*script) as call:
                    await call.agree()
                    for words, _ in FULL_CALL[:7]:
                        await call.say(words)
                    if failures == 2:                  # a first failure, read by the rules
                        await call.say("Um, what do you mean exactly?")
                        await call.press("*")
                    await call.say(FULL_CALL[7][0])
                    self.assertEqual(call.session.phase, "wrap_up")
                    await call.say("Français.")
                    await call.wait(60.0)
                    self.assertEqual((call.end.reason, call.end.disposition),
                                     ("completed", "complete"))

    async def test_a_language_the_survey_does_not_have(self):
        async with Call(says("Sorry, only English.")) as call:
            await call.listen()
            call.q.languages = ["en"]
            said = await call.say("Français, s'il vous plaît.")
            self.assertNotIn("technical problem", said)
            self.assertIsNone(call.end)

    async def test_the_model_can_come_back_after_one_failure(self):
        async with Call(LLMError("timeout"), answer("household_size", 4, "four of us")) as call:
            await call.agree()
            said = await call.say("Well, my household, let me think.")
            self.assertIn("small technical problem", said)
            self.assertIn("Type the number on your keypad", said)
            await call.say("There are four of us.")
            self.assertEqual(call.answers(), {"household_size": 4})
            self.assertEqual(call.events("call.mode"), [])

    async def test_two_failures_that_do_not_follow_each_other(self):
        async with Call(LLMError("overloaded"), answer("main_shop", "supermarket", "supermarket"),
                        LLMError("overloaded"), answer("price_change", "more", "more")) as call:
            await call.agree()
            for words in ("Four.", "Supermarket.", "Ninety dollars.", "More."):
                await call.say(words)
            self.assertEqual((len(call.answers()), call.events("call.mode")), (4, []))

    async def test_a_yes_to_the_model_that_fails_is_not_an_answer(self):
        async with Call(*script_of(FULL_CALL[:4]), says("Do you mean this week?"),
                        LLMError("overloaded")) as call:
            await call.agree()
            for words, _ in FULL_CALL[:4]:
                await call.say(words)
            await call.say("It depends.")
            said = await call.say("Yes.")
            self.assertIn("Sorry, I had a small technical problem.", said)
            self.assertNotIn("ate_less", call.answers())

    async def test_a_failure_in_the_review(self):
        async with Call(*script_of(FULL_CALL), *[LLMError("overloaded")] * 2) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            self.assertEqual(await call.say("The number of people."),
                             "Sorry, I had a small technical problem. Anything else to change?")
            said = await call.say("The number of people.")      # only the model could change it
            self.assertEqual(said, Q.prompt("thanks", "en"))

    async def test_what_the_rules_understand(self):
        async with Call(with_model=False) as call:
            await call.agree()
            await call.say("Four.")
            said = await call.cut_in("The market.", after=2.0)
            self.assertEqual(said, f"Let me finish the question. {text('main_shop')}")
            self.assertEqual(await call.say("Say that again?"), text("main_shop"))
            said = await call.say("En français, s'il vous plaît.")
            self.assertTrue(said.endswith(Q.step("main_shop").prompt("fr")), said)
            for _ in range(3):
                self.assertNotIn("Pas de problème.", said)
                said = await call.say("Euh, je ne saurais vous dire exactement.")
            self.assertEqual(said, f"Pas de problème. {Q.step('food_spend_week').prompt('fr')}")

    async def test_a_last_question_without_an_answer(self):
        async with Call(with_model=False) as call:
            await call.agree()
            for key in ("4#", "1", "90#", "1", "2", "7"):
                await call.press(key)
            self.assertEqual(await call.press("5"), phrase("say_it", "en"))
            for _ in range(3):
                said = await call.say("Hello?")
            self.assertEqual(said, Q.prompt("thanks", "en"))
            self.assertEqual((await call.finish()).reason, "completed")
            self.assertEqual(len(call.answers()), 6)


class WhenTheAppItselfFails(VoiceTestCase):
    async def test_an_unexpected_error_ends_the_call_politely(self):
        async with Call(answer("household_size", 4, "four"), expect_errors=True) as call:
            await call.agree()
            with mock.patch.object(call.engine, "submit_coded",
                                   side_effect=RuntimeError("disk full near four")):
                said = await call.say("Four.")
            self.assertIn("we have a technical problem and this call has to end", said)
            self.assertEqual(call.interview.disposition, "breakoff")   # before the last word
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("error", "breakoff"))
            line = next(entry for entry in call.log.lines if "unexpected" in entry)
            self.assertIn("RuntimeError", line)
            self.assertNotIn("disk full", line)        # the text of an error may hold an answer

    async def test_a_database_that_stays_broken_still_ends_the_call(self):
        async with Call(answer("household_size", 4, "four"), expect_errors=True) as call:
            await call.agree()
            with mock.patch.object(call.desk, "_run", side_effect=OSError("gone")):
                await call.say("Four.")
                await call.wait(60.0)
            self.assertIsNotNone(call.end)
            self.assertEqual(call.end.reason, "error")
            self.assertEqual(call.published[-1][0], "call.ended")

    async def test_a_cancelled_call_is_closed(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            call._run.cancel()
            await asyncio.gather(call._run, return_exceptions=True)
            self.assertEqual(call.interview.disposition, "breakoff")
            self.assertEqual(call.interview.meta["close_reason"], "restart")
            self.assertEqual(call.socket.closed_with, 1000)
            call._run = asyncio.ensure_future(asyncio.sleep(0))

    async def test_the_server_can_stop_twice_and_after_the_end(self):
        async with Call() as call:
            first = asyncio.ensure_future(call.session.stop("restart"))
            second = asyncio.ensure_future(call.session.stop("restart"))
            await call.idle()
            await call.finish()
            await asyncio.wait_for(asyncio.gather(first, second), 5)
            self.assertEqual(call.end.reason, "restart")

    async def test_the_server_waits_for_the_end_of_a_goodbye(self):
        async with Call() as call:
            await call.say("No.")
            stopping = asyncio.ensure_future(call.session.stop("restart"))
            await call.idle()
            self.assertIsNone(call.end)
            self.assertEqual((await call.finish()).reason, "refused")
            await asyncio.wait_for(stopping, 5)
            self.assertIsNone(call.caller.cycles[-1].cut_at)

    async def test_the_time_limit_during_the_review_is_a_normal_end(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.listen()
            self.assertEqual(call.session.phase, "wrap_up")
            call.timers.fire("deadline")
            await call.idle()
            self.assertEqual((await call.finish()).reason, "completed")

    async def test_a_tool_that_does_not_exist(self):
        async with Call(tool("send_email", to="someone"),
                        answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            self.assertEqual(call.answers(), {"household_size": 4})
            self.assertIn("There is no tool named send_email",
                          said_to_model(call.llm.requests[1]))

    async def test_an_error_after_the_apology_does_not_start_another_one(self):
        async with Call(answer("household_size", 4, "four"), expect_errors=True) as call:
            await call.agree()
            with mock.patch.object(call.engine, "submit_coded", side_effect=RuntimeError("full")):
                await call.say("Four.")
            with mock.patch.object(call.session, "_words", side_effect=RuntimeError("again")):
                self.assertEqual(await call.say_now("Hello?"), "")
            self.assertEqual((await call.finish()).reason, "error")
            self.assertEqual(str(call.events("agent.said")).count("technical problem"), 1)

    async def test_an_error_during_the_goodbye_does_not_change_the_reason(self):
        async with Call(expect_errors=True) as call:
            await call.say("No.")
            with mock.patch.object(call.session, "_words", side_effect=RuntimeError("late")):
                await call.say_now("Bye.")
            self.assertEqual((call.end.reason, call.end.disposition), ("refused", "refusal"))



class OneStepAtATime(VoiceTestCase):
    """`start`, `handle` and `stop` without the loop of `run`."""

    async def test_a_call(self):
        async with Call() as other:                    # for its desk, its engine and its fakes
            socket, clock = FakeSocket(), FakeClock()
            call = CallInfo("c_steps2345", "CA1", "VX1", "r_steps", "en", demo=True)
            events: list[str] = []
            desk = InterviewDesk(other.engine, call, emit=lambda kind, data: events.append(kind))
            timers = FakeTimers(clock)
            session = CallSession(
                call, socket, desk=desk, agent=None, questionnaire=Q, settings=other.settings,
                tools=ToolRunner(desk, Q, other.settings), latency=LatencyBook(), clock=clock,
                emit=lambda kind, data: events.append(kind), timers=timers)
            await session.start()
            clock.advance(60)
            await session.handle(TimerFired("playback"))
            await session.handle(CallerWords("Yes.", "en-US", True))
            self.assertEqual((session.phase, session.floor), ("interview", "speaking"))
            clock.advance(60)
            session._post(CallerWords("Four.", "en-US", True))
            await session.settled()
            self.assertEqual(events.count("answer.recorded"), 1)
            await session.handle(RelayClosed(1006))
            self.assertEqual((session.phase, timers.due["grace"]), ("interview", clock.now + 15))
            await session.stop("hangup")
            self.assertEqual((session.phase, events[-1]), ("closed", "call.ended"))


# --------------------------------------------------------------------------
# Callers who do anything at any moment
# --------------------------------------------------------------------------

class RandomCaller:
    """A caller, a model and a network that follow no script. The same seed gives the same call.

    What must hold after every step: something is due to happen, or the model is working; consent
    is given only once the whole text was played; no answer comes before the consent; without the
    model, the app answers at once."""

    WORDS = ("Yes.", "No.", "Four.", "There are four of us.", "Supermarket.", "Sorry, five.",
             "Actually, the market.", "Why do you ask?", "What did you say?", "Okay.", "Mm-hmm.",
             "Um", "", "Two or three", "Hello?", "That's all.", "More.", "Every day.", "Stop.",
             "I don't know.", "I'd rather not say.", "Beef, it has doubled.", "Are you a robot?",
             "En français, s'il vous plaît.", "In English please.", "Oui.", "Non.", "Quatre.")

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.gates: list[Gate] = []
        self.trace: list[Any] = []
        self.agreed = False
        self.offline = OfflineModel(Q)
        self.trouble = self.rng.choice((0.0, 0.1, 0.4))
        self.slow = self.rng.choice((0.0, 0.3, 0.7))
        self.call = Call(
            model=self.model, language=self.rng.choice(("en", "en", "fr")),
            with_model=self.rng.random() > 0.1, speed=self.rng.choice((14.0, 18.0)),
            reports=self.rng.random() < 0.5, voice_events=self.rng.random() < 0.5,
            fast_path=self.rng.choice(("off", "exact")),
            max_call_s=self.rng.choice((90, 420)), wrap_up=self.rng.random() < 0.8)

    def model(self, request: dict[str, Any]) -> list[Any]:
        rng, reply = self.rng, self.offline(request)
        said = [b["text"] for m in request["messages"] if m["role"] == "user"
                for b in m["content"] if b["type"] == "text"]
        heard = rng.choice(("four", *said[-1:]))       # a true quote, or a false one
        if rng.random() < self.trouble:
            reply = rng.choice((
                [LLMError(rng.choice(("timeout", "overloaded", "connection", "incomplete")))],
                [SpeechDelta("Well, I "), LLMError("connection")], declined(), says("So, five?"),
                [_reply([{"type": "text", "text": "Cut"}], "max_tokens")], says("One. " * 200),
                tool(rng.choice(("record_consent", "record_answer", "correct_answer", "nothing")),
                     step_id=rng.choice([s.id for s in Q.steps]), decision="yes", heard=heard,
                     answer=rng.choice(("4", "market", "yes", "words", "nan", "refused"))),
                tool("repeat_question", form=rng.choice(("full", "choices"))),
                tool("switch_language", spoken="Sure.", language=rng.choice(("en", "fr"))),
                tool("end_interview", reason=rng.choice(("stop", "erase")), heard=heard)))
        reply = list(reply)
        if rng.random() < self.slow:
            self.gates.append(Gate())
            reply.insert(rng.randrange(len(reply)), self.gates[-1])
        return reply

    async def run(self) -> None:
        async with self.call as call:
            if self.rng.random() < 0.75:
                await call.agree()
                self.check()
            for _ in range(40):
                if call.end is not None:
                    break
                await self.act()
                self.check()
            while self.gates:
                self.gates.pop().open()
            if self.rng.random() < 0.5:                # nobody does anything more
                await call.wait(600)
                if call.end is None:
                    raise AssertionError("the call never ends")

    async def act(self) -> None:
        call, rng = self.call, self.rng
        lost = call.socket.lost
        move = rng.choice(("say", "say", "say", "begin", "key", "wait", "wait", "wait", "network"))
        detail: Any = {"say": rng.choice(self.WORDS), "begin": rng.choice(("", "", "Well")),
                       "key": rng.choice("0123456789*#A"),
                       "wait": rng.choice((0.1, 0.5, 1.0, 2.0, 3.0, 6.0, 12.0, 25.0)),
                       "network": "back" if lost else "lost"}[move]
        self.trace.append((round(call.clock.now - 1000, 1), move, detail))
        if move == "wait" or (lost and move != "network"):
            await call.wait(detail if move == "wait" else 0.5)
        elif move == "network":
            if lost:
                await call.reconnect()
            elif rng.random() < 0.3:
                call.socket.lose(rng.choice((1006, 1011, 1012)))
        else:
            {"say": call.caller.say, "begin": call.caller.begin, "key": call.caller.press}[move](
                detail)
        await call.idle()
        if self.gates and rng.random() < 0.6:
            self.gates.pop(0).open()
            await call.idle()

    def check(self) -> None:
        call = self.call
        if call.end is not None:
            return
        due = set(call.timers.due) - {"warning", "deadline", "hard_stop"}
        if not due and not call.llm.stuck.is_set():
            raise AssertionError("nothing will ever happen")
        if not self.agreed and any(e["granted"] for e in call.events("call.consent")):
            self.agreed = True
            text = Q.prompt("consent_survey", call.desk.language)
            left = [(c.ends_at - call.clock.now) * call.caller.speed if c.cut_at is None
                    else len(c.text) - c.cut_at for c in call.caller.cycles if c.text == text]
            if not left or min(left) > 15:             # characters: about one second of speech
                raise AssertionError(f"consent without the whole text: {left}")
        if call.answers() and not self.agreed:
            raise AssertionError("an answer without consent")
        pause = call.settings.keypad_pause_ms          # the wait for another digit
        off = 600 * call.caller.voice_events           # or to be sure that the voice is over
        if slow := [t for t in call.events("turn.latency") if not t["rounds"]
                    and t["total_ms"] > (pause if t["path"] == "keypad" else off)]:
            raise AssertionError(f"a wait that nothing explains: {slow}")


class AnyCaller(VoiceTestCase):
    async def test_no_call_gets_stuck_or_writes_what_it_should_not(self):
        for seed in range(40):
            caller = RandomCaller(seed)
            with self.subTest(seed=seed):
                try:
                    await asyncio.wait_for(caller.run(), 30)
                except AssertionError as error:
                    raise AssertionError(f"{error}\n{caller.trace[-12:]}") from error


if __name__ == "__main__":
    unittest.main()
