"""Whole calls, from the first word to the goodbye: the scenarios of section 21 of the design.

The session, the desk, the tools, the agent and the engine are the real ones. Twilio, the caller
and the model are the fakes of voice_fakes.py. Leaving a `Call` checks what no test repeats:
every request extends the one before it, every message to Twilio is documented, no phone number
and no Twilio id leaves the process, and no unexpected error was logged.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from voice_fakes import (  # noqa: E402
    FULL_ANSWERS,
    FULL_CALL,
    Call,
    FakeLLM,
    Gate,
    OfflineModel,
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

from ndara.voice.script import phrase  # noqa: E402
from ndara.voice.types import LLMError, SpeechDelta  # noqa: E402

Q = food_pulse()


def text(step_id: str, lang: str = "en") -> str:
    return Q.step(step_id).prompt(lang)


def short(step_id: str, lang: str = "en") -> str:
    return Q.step(step_id).prompt_court(lang)


class WholeInterview(VoiceTestCase):
    async def test_a_plain_call_is_complete_with_one_model_request_per_answer(self):
        async with Call(*script_of(FULL_CALL)) as call:
            self.assertIn("I'm an A.I. interviewer, not a person.", call.last)
            self.assertIn("Do you agree to take part?", call.last)
            said = [await call.agree()]
            for words, _ in FULL_CALL:
                said.append(await call.say(words))
            goodbye = await call.say("No, that's all.")
            end = await call.finish()

            for step, heard in zip(Q.steps, said):     # word for word, never by the model
                self.assertTrue(heard.endswith(step.prompt("en")), heard)
            self.assertIn("Would you like to change any answer?", said[-1])
            self.assertEqual(goodbye, Q.prompt("thanks", "en"))
            self.assertEqual(call.answers(), FULL_ANSWERS)
            self.assertEqual((end.reason, end.disposition), ("completed", "complete"))
            self.assertEqual(call.interview.disposition, "complete")
            self.assertEqual(call.caller.goodbye, {"reason": "completed"})
            self.assertEqual(len(call.llm.requests), len(FULL_CALL))
            self.assertEqual(end.usage.input_tokens, 60 * len(FULL_CALL))

            kinds = [kind for kind, _ in call.published]
            self.assertEqual(kinds[0], "call.started")
            self.assertEqual(kinds[-1], "call.ended")
            self.assertEqual(kinds.count("answer.recorded"), 8)
            self.assertEqual([e["phase"] for e in call.events("call.phase")],
                             ["consent", "interview", "wrap_up", "closing", "closed"])
            self.assertEqual(call.events("call.ended")[0]["answered"], 8)
            self.assertEqual(
                [(q["step_id"], q["position"], q["total"], q["again"])
                 for q in call.events("question.asked")],
                [(step.id, n, 8, False) for n, step in enumerate(Q.steps, start=1)])
            self.assertEqual([e["text"] for e in call.events("caller.said")],
                             [None, *(words for words, _ in FULL_CALL), "No, that's all."])

            # What the model and Twilio are told once is not told again.
            told = str(call.llm.requests[-1]["messages"])
            self.assertEqual(told.count("The app read the announcement and the consent text"), 1)
            self.assertEqual(told.count("The caller agreed to take part."), 1)
            self.assertEqual([m["session"]["ignoreBackchannel"] for m in call.socket.sent
                              if m["type"] == "config"],
                             [True, False, True, False])   # not over yes or no, nor in the review

    async def test_every_turn_is_timed_with_its_path(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.say("No.")
            turns = call.events("turn.latency")
            self.assertEqual([t["turn"] for t in turns], list(range(1, 11)))
            self.assertEqual({t["tool"] for t in turns[1:-1]}, {"record_answer"})
            self.assertEqual([t["path"] for t in turns], ["rules", *["llm"] * 8, "rules"])
            self.assertEqual([t["step_id"] for t in turns[1:-1]], [s.id for s in Q.steps])
            self.assertEqual({t["rounds"] for t in turns[1:-1]}, {1})
            self.assertEqual(call.book.summary()["llm"]["n"], 8)
            self.assertAlmostEqual(call.book.summary()["cache_share"], 3000 / 3110, places=3)

    async def test_the_same_call_works_at_any_speed_of_the_voice(self):
        # The app only estimates when the voice ends: a slower or a faster voice must not matter.
        for speed in (11.0, 18.0):
            with self.subTest(speed=speed):
                async with Call(*script_of(FULL_CALL), speed=speed) as call:
                    await call.agree()
                    if not call.events("call.consent"):    # a yes that seemed too early
                        await call.wait(8.0)
                        self.assertIn("Now that you have heard everything", call.last)
                        await call.agree()
                    for words, _ in FULL_CALL:
                        await call.say(words)
                    await call.say("No, thank you.")
                    self.assertEqual(call.answers(), FULL_ANSWERS)
                    self.assertEqual((await call.finish()).disposition, "complete")

    async def test_the_offline_model_can_lead_a_whole_call(self):
        async with Call(model=OfflineModel(Q)) as call:
            await call.agree()
            await call.say("Four.")
            self.assertIn(Q.step("main_shop").why_for("en"), await call.say("Why do you ask?"))
            await call.say("The supermarket.")
            await call.say("Around ninety dollars.")
            await call.say("More.")
            await call.say("No.")
            await call.say("Three days.")
            await call.say("Beef and eggs.")
            self.assertIn("Okay, noted.", await call.say("Actually, five people."))
            await call.say("That's all.")
            self.assertEqual((await call.finish()).disposition, "complete")
            self.assertEqual(call.answers(), {
                "household_size": 5, "main_shop": "supermarket", "food_spend_week": 90,
                "price_change": "more", "ate_less": "no", "veg_days": 3,
                "hardest_food": "Beef and eggs."})


class Interruptions(VoiceTestCase):
    async def test_a_correction_over_the_next_question(self):
        async with Call(answer("household_size", 4, "four"),
                        correction("household_size", 5, "five, sorry",
                                   say="Five people, noted.")) as call:
            await call.agree()
            await call.say("Four.")
            said = await call.cut_in("Five, sorry, I forgot the baby.", after=2.0)
            self.assertEqual(said, f"Five people, noted. {text('main_shop')}")
            self.assertEqual(call.answers(), {"household_size": 5})
            told = said_to_model(call.llm.requests[1])
            self.assertIn("Recorded: household_size = 4. The app then asked main_shop.", told)
            self.assertIn('The caller cut in. They had heard: "Where do you".', told)
            cut = call.events("agent.interrupted")[0]
            self.assertEqual((cut["kind"], cut["step_id"], cut["exact"]),
                             ("question", "main_shop", True))
            self.assertLess(cut["question_fraction"], 0.2)
            changed = call.events("answer.corrected")[0]
            self.assertEqual((changed["old_label"], changed["new_label"]), ("4", "5"))

    async def test_a_correction_and_an_answer_in_the_same_breath(self):
        async with Call(answer("household_size", 4, "four"),
                        correction("household_size", 5, "five, sorry"),
                        answer("main_shop", "supermarket", "at the supermarket")) as call:
            await call.agree()
            await call.say("Four.")
            said = await call.cut_in("Five, sorry. And at the supermarket.", after=7.0)
            self.assertEqual(call.answers(), {"household_size": 5, "main_shop": "supermarket"})
            self.assertNotIn("Where do you", said)     # main_shop is not asked a second time
            self.assertTrue(said.endswith(text("food_spend_week")), said)
            self.assertEqual(len(call.llm.requests), 3)
            self.assertIn("main_shop is still open", said_to_model(call.llm.requests[2]))
            self.assertIn("barge_in", call.turns()["main_shop"].flags)

    async def test_an_answer_given_too_early_gets_the_whole_question(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "market", "the market"),
                        answer("main_shop", "market", "the market")) as call:
            await call.agree()
            await call.say("Four.")
            said = await call.cut_in("The market.", after=2.0)
            self.assertEqual(said, f"Let me finish the question. {text('main_shop')}")
            self.assertEqual(call.answers(), {"household_size": 4})
            await call.say("The market.")
            self.assertEqual(call.answers()["main_shop"], "market")

    async def test_a_cut_during_a_streamed_reply_drops_the_reply(self):
        gate = Gate()
        async with Call(says("I am software, ", gate, "made to run short surveys."),
                        answer("household_size", 4, "four of us")) as call:
            await call.agree()
            self.assertEqual(await call.say("Who are you?"), "I am software,")
            said = await call.cut_in("Okay. Four of us.", after=0.6)
            self.assertTrue(said.endswith(text("main_shop")), said)
            self.assertEqual(call.llm.dropped, 1)
            self.assertEqual(call.events("agent.interrupted")[0]["heard"], "I am")
            messages = call.llm.requests[1]["messages"]
            self.assertIn("Who are you?", str(messages[0]))
            self.assertEqual([m["content"] for m in messages if m["role"] == "assistant"],
                             [[{"type": "text", "text": "I am"}]])     # what they heard of it
            told = said_to_model(call.llm.requests[1])
            self.assertIn("Okay. Four of us.", told)
            self.assertIn("The caller spoke again before the end of that reply. They heard only "
                          "these words of it. The rest was dropped.", told)

    async def test_a_reply_cut_before_its_first_word_leaves_no_trace_but_a_note(self):
        async with Call(says("I am software, ", Gate(), "made to run short surveys."),
                        answer("household_size", 4, "four of us")) as call:
            await call.agree()
            await call.say("Who are you?")
            await call.cut_in("Four of us.", after=0.05)
            messages = call.llm.requests[1]["messages"]
            self.assertEqual([m for m in messages if m["role"] == "assistant"], [])
            self.assertIn("They heard nothing of that reply. It was dropped.",
                          said_to_model(call.llm.requests[1]))

    async def test_a_cut_after_a_complete_reply_leaves_the_reply_as_it_was(self):
        async with Call(says("I am software, made to run short surveys."),
                        answer("household_size", 4, "four of us")) as call:
            await call.agree()
            await call.say("Who are you?")
            await call.cut_in("Four of us.", after=2.0)
            messages = call.llm.requests[1]["messages"]
            self.assertEqual(messages[2]["content"][-1]["text"],
                             "I am software, made to run short surveys.")
            self.assertIn("They had heard only the first 6 words of your last reply.",
                          said_to_model(call.llm.requests[1]))

    async def test_a_caller_who_goes_on_while_the_model_thinks(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")],
                        answer("household_size", 5, "five")) as call:
            await call.agree()
            await call.say("Four.")
            await call.say_now("No wait, five.")
            self.assertEqual(call.llm.dropped, 1)
            self.assertEqual(call.answers(), {"household_size": 5})
            words = [b["text"] for b in call.llm.requests[1]["messages"][0]["content"]]
            self.assertEqual(words, ["Four.", "No wait, five."])
            self.assertEqual(call.turns()["household_size"].raw_text, "Four. / No wait, five.")

    async def test_an_answer_that_is_ready_waits_for_the_end_of_the_sentence(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")],
                        answer("household_size", 5, "five")) as call:
            await call.agree()
            await call.say("Four.")
            call.caller.begin("No")                    # the caller starts again
            await call.idle()
            gate.open()                                # and the model has its answer
            await call.idle()
            self.assertEqual(call.answers(), {})
            self.assertEqual(call.last, "")
            await call.say_now("No, five.")
            self.assertEqual(call.answers(), {"household_size": 5})

    async def test_a_sentence_that_never_comes_releases_the_answer(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            call.caller.begin("Um")
            await call.idle()
            gate.open()
            await call.wait(2.0)
            self.assertEqual(call.answers(), {})
            await call.wait(1.0)
            self.assertEqual(call.answers(), {"household_size": 4})
            self.assertTrue(call.last.endswith(text("main_shop")))

    async def test_a_cough_brings_the_question_back(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "market", "market")) as call:
            await call.agree()
            await call.say("Four.")
            await call.cough(after=2.0)
            self.assertEqual(call.last, "")
            await call.wait(3.0)
            self.assertEqual(call.last, text("main_shop"))   # hardly heard: in full
            self.assertEqual([(q["step_id"], q["again"]) for q in call.events("question.asked")],
                             [("household_size", False), ("main_shop", False),
                              ("main_shop", True)])
            self.assertTrue(call.caller.ignores_okay)
            await call.say("Market.")
            told = said_to_model(call.llm.requests[1])
            self.assertIn("They said nothing more. The app asked again what was open.", told)

    async def test_a_cough_near_the_end_of_the_question_changes_nothing(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "market", "market")) as call:
            await call.agree()
            await call.say("Four.")
            await call.cough(after=9.0)
            await call.wait(4.0)
            self.assertEqual(call.last, "")
            await call.say_now("Market.")
            self.assertEqual(call.answers()["main_shop"], "market")

    async def test_okay_over_a_question_is_not_an_answer(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            self.assertTrue(call.caller.ignores_okay)
            await call.wait(1.5)
            voice = call.caller.playing()
            call.caller.say("Okay.")                   # Twilio keeps it
            call.caller.socket.put({"type": "prompt", "voicePrompt": "Mm-hmm.", "lang": "en-US",
                                    "last": True})     # and sometimes lets one through
            await call.idle()
            self.assertIs(call.caller.playing(), voice)
            self.assertEqual(len(call.llm.requests), 1)

    async def test_an_early_yeah_answers_a_yes_no_question(self):
        async with Call(*script_of(FULL_CALL[:4]), answer("ate_less", "yes", "yeah")) as call:
            await call.agree()
            for words, _ in FULL_CALL[:4]:
                await call.say(words)
            self.assertFalse(call.caller.ignores_okay)
            await call.cut_in("Yeah.", after=7.0)
            self.assertEqual(call.answers()["ate_less"], "yes")


class QuestionsFromTheCaller(VoiceTestCase):
    async def test_why_gives_the_approved_reason_then_the_question(self):
        async with Call(tool("explain_question", step_id="household_size"),
                        answer("household_size", 4, "four")) as call:
            await call.agree()
            said = await call.say("Why do you ask?")
            self.assertEqual(
                said, f"{Q.step('household_size').why_for('en')} {short('household_size')}")
            self.assertEqual(call.events("question.explained"), [{"step_id": "household_size"}])
            await call.say("Four.")
            self.assertEqual(call.answers(), {"household_size": 4})

    async def test_a_reply_without_a_question_is_followed_by_the_open_question(self):
        async with Call(says("I am software, not a person.")) as call:
            await call.agree()
            said = await call.say("Are you a robot?")
            self.assertEqual(said, f"I am software, not a person. {short('household_size')}")
            self.assertEqual(call.answers(), {})

    async def test_a_family_that_must_be_counted_is_read_back_once(self):
        # Nobody said "five". The interviewer says it back, and one yes is enough.
        async with Call(says("So five people, counting you?"),
                        answer("household_size", 5, "me, my wife and three kids")) as call:
            await call.agree()
            said = await call.say("Me, my wife and three kids.")
            self.assertEqual(said, "So five people, counting you?")
            self.assertEqual(call.answers(), {})
            said = await call.say("Yes.")
            self.assertTrue(said.endswith(text("main_shop")), said)
            self.assertEqual(call.answers(), {"household_size": 5})
            self.assertIn("read_back", call.turns()["household_size"].flags)
            self.assertEqual(call.turns()["household_size"].relances, 1)

    async def test_a_choice_nobody_named_is_read_back_by_the_app(self):
        # The model reads "that place with the red sign" as a supermarket. It may be right: the
        # app asks, and a plain yes is enough, without the model.
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "supermarket", "that place with the red sign"),
                        answer("food_spend_week", 90, "ninety")) as call:
            await call.agree()
            await call.say("Four.")
            said = await call.say("That place with the red sign.")
            self.assertEqual(said, "So I'll note: supermarket. Is that right?")
            self.assertNotIn("main_shop", call.answers())
            said = await call.say("Yes.")
            self.assertTrue(said.endswith(text("food_spend_week")), said)
            self.assertEqual(len(call.llm.requests), 2)
            turn = call.turns()["main_shop"]
            self.assertEqual(turn.code, "supermarket")
            self.assertLessEqual({"read_back", "interpreted"}, set(turn.flags))
            self.assertIn("red sign", turn.raw_text)
            await call.say("Ninety.")
            self.assertIn("Recorded: main_shop = supermarket.", said_to_model(call.llm.requests[2]))

    async def test_a_no_to_what_the_app_read_back(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "supermarket", "can you hear me now"),
                        says("Sorry. Where do you buy most of your food?"),
                        answer("main_shop", "market", "the market")) as call:
            await call.agree()
            await call.say("Four.")
            self.assertIn("supermarket", await call.say("Can you hear me now?"))
            said = await call.say("No.")
            self.assertEqual(said, "Sorry. Where do you buy most of your food?")
            self.assertNotIn("main_shop", call.answers())
            await call.say("At the market.")
            self.assertEqual(call.answers()["main_shop"], "market")

    async def test_a_yes_before_the_choice_was_read_back_records_nothing(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "supermarket", "that place with the red sign"),
                        says("Is it a supermarket?")) as call:
            await call.agree()
            await call.say("Four.")
            await call.say("That place with the red sign.")
            said = await call.cut_in("Yes.", after=0.7)        # "So I'll"
            self.assertEqual(said, "Is it a supermarket?")
            self.assertNotIn("main_shop", call.answers())

    async def test_a_number_nobody_said_is_refused_then_accepted_once_confirmed(self):
        async with Call(answer("household_size", 5, "me, my wife and three kids"),
                        says("So five people, counting you?"),
                        answer("household_size", 5, "yes")) as call:
            await call.agree()
            said = await call.say("Me, my wife and three kids.")
            self.assertEqual(said, "So five people, counting you?")
            self.assertEqual(call.answers(), {})
            self.assertEqual(call.events("answer.rejected")[0]["reason"], "number_not_heard")
            await call.say("Yes.")
            turn = call.turns()["household_size"]
            self.assertEqual(turn.value_num, 5)
            self.assertIn("read_back", turn.flags)
            times = call.events("turn.latency")[1]     # both requests of the turn count
            self.assertEqual((times["rounds"], times["input_tokens"], times["output_tokens"]),
                             (2, 2 * 3110, 2 * 40))

    async def test_a_confirmation_that_is_refused_does_not_record(self):
        async with Call(answer("household_size", 5, "me, my wife and three kids"),
                        says("So five people, counting you?"),
                        answer("household_size", 5, "me, my wife and three kids"),
                        says("How many people, then?"),
                        answer("household_size", 6, "six")) as call:
            await call.agree()
            await call.say("Me, my wife and three kids.")
            await call.say("No.")
            self.assertEqual(call.answers(), {})
            await call.say("Six, with my mother.")
            self.assertEqual(call.answers(), {"household_size": 6})

    async def test_what_the_model_may_not_write(self):
        cases = {
            "a number nobody said": answer("household_size", 4, "it depends"),
            "words nobody said": answer("household_size", 4, "four of us"),
            "another question": answer("main_shop", "market", "it depends"),
            "an unknown question": answer("age", 30, "it depends"),
            "a number out of bounds": answer("household_size", 40, "it depends"),
        }
        for name, proposal in cases.items():
            with self.subTest(name):
                async with Call(proposal, says("How many people live with you?")) as call:
                    await call.agree()
                    self.assertEqual(await call.say("Well, it depends."),
                                     "How many people live with you?")
                    self.assertEqual(call.answers(), {})
                    result = call.llm.requests[1]["messages"][-1]["content"][0]
                    self.assertTrue(result["is_error"])

    async def test_an_unknown_option_is_refused(self):
        async with Call(answer("household_size", 4, "four"),
                        answer("main_shop", "pharmacy", "the pharmacy"),
                        says("Is that a small shop?")) as call:
            await call.agree()
            await call.say("Four.")
            await call.say("The pharmacy.")
            self.assertEqual(set(call.answers()), {"household_size"})
            self.assertIn("must be supermarket, market, small_shop, other",
                          said_to_model(call.llm.requests[2]))

    async def test_two_refusals_in_a_row_end_with_the_keypad_menu(self):
        wrong = answer("household_size", 4, "it depends")
        async with Call(wrong, answer("household_size", 4, "it depends")) as call:
            await call.agree()
            said = await call.say("Well, it depends.")
            self.assertIn("Sorry, I didn't get that.", said)
            self.assertIn("Type the number on your keypad", said)
            self.assertEqual(len(call.llm.requests), 2)    # never a third one


class Corrections(VoiceTestCase):
    async def test_a_correction_in_the_review_reopens_a_question(self):
        script = [*script_of(FULL_CALL[:4]), answer("ate_less", "no", "no"),
                  *script_of(FULL_CALL[6:]),
                  correction("ate_less", "yes", "we did skip meals"),
                  answer("cut_first", "meat_fish", "meat")]
        async with Call(*script) as call:
            await call.agree()
            for words, _ in FULL_CALL[:4]:
                await call.say(words)
            self.assertTrue((await call.say("No.")).endswith(text("veg_days")))
            for words, _ in FULL_CALL[6:]:
                await call.say(words)
            self.assertNotIn("cut_first", call.answers())
            said = await call.say("Actually we did skip meals.")
            self.assertTrue(said.endswith(text("cut_first")), said)
            self.assertEqual(call.session.phase, "interview")
            said = await call.say("Meat.")             # the last question again: a new review
            self.assertTrue(said.endswith("Would you like to change any answer? Yes or no?"), said)
            await call.say("No.")
            self.assertEqual((await call.finish()).disposition, "complete")
            self.assertEqual(call.answers()["cut_first"], "meat_fish")
            self.assertEqual(call.answers()["ate_less"], "yes")

    async def test_a_correction_drops_a_question_that_no_longer_applies(self):
        script = [*script_of(FULL_CALL[:6]), correction("ate_less", "no", "nobody skipped a meal"),
                  *script_of(FULL_CALL[6:])]
        async with Call(*script) as call:
            await call.agree()
            for words, _ in FULL_CALL[:6]:
                await call.say(words)
            self.assertEqual(call.answers()["cut_first"], "meat_fish")
            said = await call.say("Sorry, no, nobody skipped a meal.")
            self.assertIn(short("veg_days"), said)     # heard in full once already
            self.assertNotIn("cut_first", call.answers())
            self.assertEqual(call.events("answer.corrected")[0]["dropped"], ["cut_first"])
            for words, _ in FULL_CALL[6:]:
                await call.say(words)
            await call.say("No.")
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_yes_in_the_review_asks_which_answer(self):
        async with Call(*script_of(FULL_CALL),
                        correction("main_shop", "market", "the market")) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            self.assertEqual(await call.say("Yes."), "Which answer would you like to change?")
            said = await call.say("The shop. It's the market.")
            self.assertEqual(said, "Okay, noted. Anything else to change?")
            self.assertEqual(call.answers()["main_shop"], "market")
            await call.listen()
            await call.wait(6.5)                       # silence is a no here, and a shorter one
            self.assertTrue(call.last.endswith(Q.prompt("thanks", "en")), call.last)
            self.assertEqual((await call.finish()).reason, "completed")


class Consent(VoiceTestCase):
    async def test_a_yes_over_the_text_is_asked_again(self):
        for way in ("words", "key"):
            with self.subTest(way):
                async with Call() as call:
                    await call.wait(5.0)
                    await (call.say_now("Yes, sure.") if way == "words" else call.press("1"))
                    self.assertEqual(call.events("call.consent"), [])
                    self.assertEqual(call.events("keypad.input"), [] if way == "words" else [
                        {"digits": "1", "accepted": False}])
                    await call.listen()
                    await call.wait(2.0)
                    self.assertIn("Now that you have heard everything", call.last)
                    self.assertEqual(call.answers(), {})
                    await call.listen()
                    said = await (call.say("Yes.") if way == "words" else call.press("1"))
                    self.assertTrue(said.endswith(text("household_size")), said)
                    self.assertEqual(call.events("call.consent")[0]["method"],
                                     "voice" if way == "words" else "dtmf")

    async def test_a_no_ends_the_call_at_once_even_over_the_text(self):
        for way in ("no", "stop", "key"):
            with self.subTest(way):
                async with Call() as call:
                    await call.wait(9.0)
                    said = await (call.press("2") if way == "key" else call.say_now(
                        "No, thank you." if way == "no" else "Stop."))
                    self.assertEqual(said, Q.prompt("refusal_ack", "en"))
                    consent = call.caller.cycles[2]
                    self.assertIsNotNone(consent.cut_at)   # the goodbye takes its place
                    end = await call.finish()
                    self.assertEqual((end.reason, end.disposition), ("refused", "refusal"))
                    self.assertEqual(call.llm.requests, [])

    async def test_key_nine_starts_again_in_the_other_language(self):
        async with Call(answer("household_size", 4, "quatre")) as call:
            await call.wait(4.0)
            said = await call.press("9")
            self.assertIn("Bonjour, ici Ndara.", said)
            self.assertIn("Acceptez-vous de participer ?", said)
            self.assertIn("For English, press nine.", said)
            self.assertEqual(call.caller.language, "fr-FR")
            self.assertEqual([c.lang for c in call.caller.cycles[-3:]], ["fr-FR", "en-US", "fr-FR"])
            said = await call.say("Oui.")
            self.assertEqual(said, f"Merci. {text('household_size', 'fr')}")
            await call.say("Quatre.")
            self.assertEqual(call.interview.language, "fr")

    async def test_a_question_before_the_consent_is_answered(self):
        async with Call(says("I am software, not a person."),
                        tool("record_consent", decision="yes", heard="happy to help"),
                        ) as call:
            said = await call.say("Who is this?")
            self.assertEqual(said, "I am software, not a person. So, do you agree to take part? "
                                   "Please say yes or no.")
            said = await call.say("Well, if it is short, I'd be happy to help.")
            self.assertTrue(said.endswith(text("household_size")), said)
            proof = call.interview.meta["consent"]
            self.assertEqual(proof["words"], "Well, if it is short, I'd be happy to help.")

    async def test_the_model_cannot_take_vague_words_for_a_yes(self):
        for words in ("Maybe later.", "I'd have to ask my wife.", "Take me off your list.",
                      "Well, I suppose I could do that."):
            with self.subTest(words):
                async with Call(tool("record_consent", decision="yes", heard=words)) as call:
                    said = await call.say(words)
                    self.assertEqual(said, phrase("consent_again", "en"))
                    self.assertEqual(call.events("call.consent"), [])
                    self.assertEqual([e["text"] for e in call.events("caller.said")], [None])
                    self.assertNotIn("consent", call.interview.meta)

    async def test_words_said_before_agreeing_are_neither_shown_nor_stored(self):
        async with Call(says("It is about the cost of food.")) as call:
            await call.say("My name is Ann and I live on Elm Street.")
            await call.agree()
            before = call.events("caller.said")[0]
            self.assertIsNone(before["text"])
            self.assertEqual(call.events("caller.said")[1]["text"], None)
            self.assertNotIn("Elm Street", str(call.published))
            rows = call.store.conn.execute("SELECT payload FROM events").fetchall()
            self.assertNotIn("Elm Street", str([tuple(r) for r in rows]))

    async def test_an_answer_proposed_before_the_consent_is_not_written(self):
        async with Call(answer("household_size", 4, "we are four"),
                        says("First, do you agree to take part?"),
                        tool("record_consent", decision="yes", heard="yes")) as call:
            said = await call.say("Well, we are four at home.")
            self.assertEqual(said, "First, do you agree to take part?")
            self.assertTrue(call.llm.requests[1]["messages"][-1]["content"][0]["is_error"])
            self.assertEqual((call.answers(), call.events("answer.recorded")), ({}, []))
            said = await call.agree()                  # the model had asked, so it judges the yes
            self.assertTrue(said.endswith(text("household_size")), said)
            self.assertEqual(call.answers(), {})       # the early answer does not come back

    async def test_three_unclear_answers_end_the_call(self):
        async with Call(*[tool("record_consent", decision="yes", heard="maybe")
                          for _ in range(3)]) as call:
            self.assertIn("do you agree to take part?", await call.say("Not sure, maybe."))
            await call.say("Well, not maybe.")
            said = await call.say("No idea, maybe.")
            self.assertIn("I did not get a clear answer", said)
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("silence", "breakoff"))
            self.assertEqual(call.answers(), {})

    async def test_silence_after_the_text(self):
        async with Call() as call:
            await call.listen()
            for _ in range(2):
                await call.wait(10.0)
                self.assertIn("press one for yes, two for no", call.last)
                await call.listen()
                call._acts()
            end = await call.finish()
            self.assertIn("I can't hear anyone", call.last)
            self.assertEqual((end.reason, end.disposition), ("silence", "breakoff"))


class Keypad(VoiceTestCase):
    async def test_words_take_the_place_of_what_was_being_typed(self):
        async with Call(answer("household_size", 4, "four, sorry")) as call:
            await call.agree()
            await call.listen()
            await call.press("1")                      # of "12", perhaps
            await call.say_now("Four, sorry.")
            await call.press("1")
            await call.press("2#")
            self.assertEqual(call.answers(), {"household_size": 4, "main_shop": "supermarket",
                                              "food_spend_week": 2})

    async def test_a_key_over_a_question_is_not_a_remark(self):
        async with Call(says("I am software.")) as call:
            await call.agree()
            await call.press("4#")
            await call.wait(3.0)
            await call.press("2")
            await call.say("Are you a robot?")
            told = said_to_model(call.llm.requests[0])
            self.assertIn("Recorded by keypad: main_shop = market.", told)
            self.assertNotIn("cut in", told)

    async def test_a_key_in_the_middle_of_a_question(self):
        async with Call(with_model=False) as call:
            await call.agree()
            await call.press("4#")
            await call.wait(3.0)
            await call.press("2")
            cut = call.events("agent.interrupted")[-1]
            self.assertEqual((cut["step_id"], cut["exact"]), ("main_shop", False))
            self.assertTrue(0.1 < cut["question_fraction"] < 0.6, cut)
            self.assertEqual(call.answers()["main_shop"], "market")

    async def test_a_whole_call_with_the_keys(self):
        async with Call() as call:
            await call.listen()
            self.assertEqual(await call.press("1"), f"Thank you. {text('household_size')}")
            self.assertEqual(await call.press("*"), text("household_size"))
            said = await call.press("99")
            self.assertIn("I can take a number from one to twenty.", said)
            self.assertTrue((await call.press("4#")).endswith(text("main_shop")))
            self.assertIn("Press one for supermarket", await call.press("7"))
            self.assertTrue((await call.press("1")).endswith(text("food_spend_week")))
            await call.press("12")
            await call.press("*")                      # clears what was typed
            await call.press("120")
            await call.wait(3.0)                       # a pause ends the number
            self.assertTrue(call.last.endswith(text("price_change")), call.last)
            await call.press("1")
            await call.press("1")
            self.assertEqual(await call.press("#"), f"No problem. {text('veg_days')}")
            self.assertTrue((await call.press("7")).endswith(text("hardest_food")))
            self.assertEqual(await call.press("5"), "Please say your answer.")
            self.assertIn("Would you like to change any answer?", await call.press("#"))
            self.assertIn("Press one to change an answer", await call.press("8"))
            self.assertEqual(await call.press("2"), Q.prompt("thanks", "en"))
            end = await call.finish()

            self.assertEqual((end.reason, end.disposition), ("completed", "complete"))
            self.assertEqual(call.llm.requests, [])
            self.assertEqual(call.answers(), {
                "household_size": 4, "main_shop": "supermarket", "food_spend_week": 120,
                "price_change": "more", "ate_less": "yes", "cut_first": "__ref__",
                "veg_days": 7, "hardest_food": "__ref__"})
            self.assertEqual({t.method for t in call.turns().values()}, {"dtmf"})
            self.assertEqual(
                [(e["digits"], e["accepted"]) for e in call.events("keypad.input")],
                [("1", True), ("*", True), (None, False), ("4", True), (None, False), ("1", True),
                 ("120", True), ("1", True), ("1", True), ("#", True), ("7", True), (None, False),
                 ("#", True), (None, False), ("2", True)])
            times = call.events("turn.latency")
            self.assertEqual({t["path"] for t in times}, {"keypad"})
            self.assertEqual([t["total_ms"] for t in times if t["total_ms"]], [2500])   # the pause

    async def test_a_key_while_the_model_thinks_wins(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")],
                        answer("main_shop", "market", "market")) as call:
            await call.agree()
            await call.say("Four.")
            await call.press("5#")
            self.assertEqual(call.llm.dropped, 1)
            self.assertEqual(call.answers(), {"household_size": 5})
            await call.say("Market.")
            told = said_to_model(call.llm.requests[1])
            self.assertIn("Recorded by keypad: household_size = 5. The app then asked main_shop.",
                          told)
            self.assertNotIn("cut in", told)           # a key is not a remark

    async def test_two_failures_offer_the_keys_and_the_keys_work(self):
        async with Call(*[says("Sorry, I did not catch that.") for _ in range(4)]) as call:
            await call.agree()
            for _ in range(3):
                said = await call.say("Blah blah.")
                self.assertNotIn("keypad", said)
            said = await call.say("Blah blah.")
            self.assertIn("Type the number on your keypad, then press the pound key.", said)
            await call.listen()
            await call.press("3#")
            self.assertEqual(call.answers(), {"household_size": 3})


    async def test_a_number_typed_before_the_agreement_is_not_shown(self):
        async with Call() as call:
            await call.wait(3.0)
            for key in "4155552671":                   # over the announcement
                await call.press(key)
            await call.listen()
            await call.wait(2.0)
            for key in "4155":                         # and after the question
                await call.press(key)
                await call.listen()
                if call.end is not None:
                    break
            shown = {e["digits"] for e in call.events("keypad.input")}
            self.assertLessEqual(shown, {"1", "2"})

    async def test_a_number_typed_at_a_question_is_not_shown(self):
        async with Call(with_model=False) as call:
            await call.agree()
            await call.press("4#")
            shown = len(call.events("keypad.input"))
            for key in "908":                          # none of them is a choice
                await call.press(key)
            self.assertEqual([e["digits"] for e in call.events("keypad.input")[shown:]],
                             [None] * 3)


class ModelTrouble(VoiceTestCase):
    async def test_the_model_is_down_from_the_third_question(self):
        async with Call(*script_of(FULL_CALL[:2]), *[LLMError("overloaded", "529")] * 3) as call:
            await call.agree()
            await call.say("There are four of us.")
            await call.say("At the supermarket.")
            said = await call.say("A hundred and twenty dollars.")    # plain enough for the rules
            self.assertTrue(said.endswith(text("price_change")), said)
            self.assertEqual(call.events("call.mode"), [])
            said = await call.say("Well, I would say the bill keeps going up.")
            self.assertIn("Sorry, I had a small technical problem.", said)
            self.assertIn("Press one for", said)
            self.assertEqual(call.events("call.mode"), [{"mode": "rules", "reason": "overloaded"}])
            await call.say("More.")
            await call.press("1")
            await call.say("Meat.")
            await call.say("Two.")                     # the model gets another try, and fails
            said = await call.say("Beef.")
            self.assertEqual(said, f"Got it. {Q.prompt('thanks', 'en')}")    # no final review
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("completed", "complete"))
            self.assertEqual(len(call.llm.requests), 5)
            self.assertEqual(len(call.events("call.mode")), 1)
            self.assertEqual(call.answers()["food_spend_week"], 120)
            self.assertIn("Recorded: food_spend_week = 120.", said_to_model(call.llm.requests[3]))
            self.assertEqual([t["path"] for t in call.events("turn.latency")],
                             [*["rules", "llm", "llm"], *["rules"] * 3, "keypad", *["rules"] * 3])

    async def test_the_model_comes_back_after_an_outage(self):
        down = [LLMError("timeout")] * 2
        async with Call(*down, answer("veg_days", 2, "a couple of days"),
                        answer("hardest_food", "words", "beef")) as call:
            await call.agree()
            for words in ("Four.", "Supermarket.", "Ninety.", "More.", "No."):
                await call.say(words)
            self.assertEqual((len(call.llm.requests), len(call.answers())), (2, 5))
            said = await call.say("Oh, a couple of days.")         # the rules could not read this
            self.assertTrue(said.endswith(text("hardest_food")), said)
            told = said_to_model(call.llm.requests[2])
            self.assertIn("Recorded: ate_less = no. The app then asked veg_days.", told)
            self.assertNotIn("Ninety", told)           # words that the rules have handled
            self.assertEqual([e["mode"] for e in call.events("call.mode")], ["rules", "llm"])
            said = await call.say("Beef.")             # and with the model, the review is back
            self.assertIn("change", said)
            self.assertEqual(call.session.phase, "wrap_up")
            await call.say("No, that's all.")
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_the_rules_alone_can_lead_a_call(self):
        async with Call(with_model=False) as call:
            await call.agree()
            self.assertIn("household", await call.say("Could you repeat that?"))
            self.assertIn(Q.step("household_size").why_for("en"), await call.say("Why?"))
            for words in ("Four.", "Supermarket.", "I don't know.", "The same.", "No.", "Five."):
                await call.say(words)
            said = await call.say("Coffee.")
            self.assertTrue(said.endswith(Q.prompt("thanks", "en")), said)
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_the_goodbye_does_not_cut_off_the_words_before_it(self):
        async with Call(with_model=False) as call:
            await call.agree()
            for key in ("4#", "1", "90#", "1", "2", "7"):          # nobody cut down: one less
                await call.press(key)
            await call.say("Coffee.")
            thanks, goodbye = call.caller.cycles[-2:]
            self.assertEqual((thanks.text, thanks.cut_at), ("Got it.", None))
            self.assertEqual(goodbye.text, Q.prompt("thanks", "en"))
            self.assertAlmostEqual(goodbye.starts_at, thanks.ends_at)
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_a_lost_connection_is_tried_once_more_in_silence(self):
        for lost in (LLMError("connection"), []):      # with an error, or without a word
            async with Call(lost, answer("household_size", 4, "four")) as call:
                await call.agree()
                said = await call.say("Four.")
                self.assertTrue(said.endswith(text("main_shop")), said)
                self.assertEqual(len(call.llm.requests), 2)

    async def test_an_error_after_a_few_words_is_not_tried_again(self):
        async with Call([SpeechDelta("I am a "), LLMError("connection")],
                        answer("household_size", 4, "four")) as call:
            await call.agree()
            said = await call.say("Who are you exactly?")
            self.assertIn("I am a", said)
            self.assertIn("Sorry, I had a small technical problem.", said)
            await call.say("Four.")
            self.assertEqual(call.answers(), {"household_size": 4})
            told = said_to_model(call.llm.requests[1])
            self.assertIn("A technical problem cut that reply. The caller heard only these words "
                          "of it.", told)
            self.assertEqual(call.llm.requests[1]["messages"][2]["content"],
                             [{"type": "text", "text": "I am a"}])

    async def test_a_refused_request_leaves_the_words_out(self):
        async with Call(declined(), answer("household_size", 4, "four")) as call:
            await call.agree()
            said = await call.say("Tell me how to make something awful.")
            self.assertTrue(said.startswith("Let's get back to the survey."), said)
            self.assertIn("household", said)
            await call.say("Four.")
            told = str(call.llm.requests[1]["messages"])
            self.assertNotIn("awful", told)
            self.assertIn("could not be processed and were left out", told)
            self.assertEqual(call.turns()["household_size"].raw_text, "Four.")
            self.assertEqual(call.events("call.mode"), [])

    async def test_a_fallback_in_the_middle_of_a_reply_is_replayed_as_documented(self):
        lost = call_block("record_answer", step_id="household_size")
        kept = call_block("record_answer", step_id="household_size", answer="4", heard="four")
        handover = {"type": "fallback", "from": {"model": "claude-opus-5-6"},
                    "to": {"model": "claude-opus-4-8"}}
        whole = _reply([{"type": "text", "text": "Okay. "}, lost, handover, kept], "tool_use")
        rescued = replace(whole, tool_call=replace(whole.tool_call, id=kept["id"],
                                                   input=kept["input"]),
                          extra_tool_ids=(), model="claude-opus-4-8", fallback=True)
        async with Call([SpeechDelta("Okay. "), rescued],
                        answer("main_shop", "market", "market")) as call:
            await call.agree()
            said = await call.say("Four.")
            self.assertEqual(said, f"Okay. {text('main_shop')}")
            await call.say("Market.")
            replayed = call.llm.requests[1]["messages"][2]["content"]
            self.assertEqual([b["type"] for b in replayed], ["text", "fallback", "tool_use"])
            self.assertEqual(replayed[-1]["id"], kept["id"])
            self.assertTrue(call.events("turn.latency")[1]["fallback"])

    async def test_a_slow_model_gets_a_short_filler(self):
        gate = Gate()
        async with Call([gate, *answer("household_size", 4, "four")]) as call:
            await call.agree()
            await call.say("Four.")
            await call.wait(1.0)
            self.assertEqual(call.last, "")
            await call.wait(1.0)
            self.assertEqual(call.last, "One moment.")
            await call.wait(3.0)
            self.assertEqual(call.last, "One moment.")     # once
            gate.open()
            await call.idle()
            self.assertEqual(call.last, f"One moment. Okay, noted. {text('main_shop')}")
            turn = call.events("turn.latency")[-1]
            self.assertTrue(turn["filler"])
            self.assertEqual(turn["total_ms"], 5000)       # to the answer, not to the filler


class Endings(VoiceTestCase):
    async def test_three_silences(self):
        async with Call(answer("household_size", 4, "four")) as call:
            await call.agree()
            await call.say("Four.")
            for asked in (f"^Are you still there? {short('main_shop')}$",
                          f"^{short('main_shop')} Press one for supermarket",
                          "^I can't hear anyone"):
                await call.listen()
                call._acts()
                await call.wait(7.5)
                self.assertEqual(call.last, "")
                await call.wait(1.0)
                self.assertRegex(call.last, asked.replace("?", "[?]"))
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("silence", "breakoff"))
            self.assertEqual(call.answers(), {"household_size": 4})
            self.assertEqual(len(call.events("turn.latency")), 2)      # a silence is not a turn

    async def test_words_after_a_silence_start_the_count_again(self):
        async with Call(*script_of(FULL_CALL[:3])) as call:
            await call.agree()
            for words, _ in FULL_CALL[:3]:
                await call.listen()
                await call.wait(9.0)
                self.assertIn("Are you still there?", call.last)
                await call.say(words)
            self.assertEqual(len(call.answers()), 3)
            self.assertIn("No answer was taken. The app asked food_spend_week again.",
                          said_to_model(call.llm.requests[2]))
            told = str(call.llm.requests[2]["messages"])
            self.assertEqual(told.count("The app read the announcement"), 1)

    async def test_the_time_limit(self):
        async with Call(*script_of(FULL_CALL[:2]), max_call_s=90) as call:
            await call.agree()
            await call.say("There are four of us.")
            await call.listen()
            await call.wait(45.1 - (call.clock.now - 1000.0))
            said = await call.say_now("At the supermarket.")
            self.assertIn("We have less than a minute left.", said)
            self.assertTrue(said.endswith(text("food_spend_week")), said)
            while call.end is None:
                await call.wait(5.0)
            self.assertIn("We are out of time", call.last)
            self.assertEqual((call.end.reason, call.end.disposition), ("max_duration", "breakoff"))
            self.assertLess(call.end.duration_s, 110)

    async def test_a_hang_up_keeps_what_was_answered(self):
        async with Call(*script_of(FULL_CALL[:5])) as call:
            await call.agree()
            for words, _ in FULL_CALL[:5]:
                await call.say(words)
            call.caller.hang_up()
            await call.idle()
            self.assertEqual((call.end.reason, call.end.disposition), ("hangup", "partial"))
            self.assertEqual(len(call.answers()), 5)
            self.assertEqual(call.interview.meta["close_reason"], "hangup")

    async def test_a_hang_up_during_the_goodbye_changes_nothing(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.say("No.")
            await call.wait(1.0)
            call.caller.hang_up()
            await call.idle()
            self.assertEqual((call.end.reason, call.end.disposition), ("completed", "complete"))

    async def test_stop_in_the_middle(self):
        async with Call(*script_of(FULL_CALL[:2])) as call:
            await call.agree()
            await call.say("There are four of us.")
            await call.say("At the supermarket.")
            said = await call.cut_in("I have to go.", after=1.0)
            self.assertIn("Of course, we stop here.", said)
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("stopped", "breakoff"))
            self.assertEqual(len(call.llm.requests), 2)
            self.assertEqual(len(call.answers()), 2)

    async def test_delete_my_answers(self):
        async with Call(*script_of(FULL_CALL[:2])) as call:
            await call.agree()
            await call.say("There are four of us.")
            await call.say("At the supermarket.")
            said = await call.say("Please delete my answers.")
            self.assertIn("Your answers are deleted.", said)
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("erased", "refusal"))
            self.assertEqual(call.answers(), {})
            self.assertEqual(call.events("call.erased"), [{}])
            self.assertEqual([(t.raw_text, t.code, t.value_num)
                              for t in call.store.turns(call.desk.interview_id)],
                             [(None, None, None)] * 2)
            self.assertEqual(call.interview.respondent_hash, "")

    async def test_the_model_understands_that_they_want_to_end(self):
        # No rule knows these sentences. The same tool ends the call in three ways.
        first = script_of(FULL_CALL[:1])
        for script, words, reason, how in (
                (first, "Look, my bus is here, I need to run.", "stop", ("stopped", "breakoff")),
                (first, "Could you get rid of all that?", "erase", ("erased", "refusal")),
                (script_of(FULL_CALL), "All fine as it is.", "stop", ("completed", "complete"))):
            with self.subTest(words):
                end = tool("end_interview", reason=reason, heard=words.rstrip(".?"))
                async with Call(*script, end) as call:
                    await call.agree()
                    for sentence, _ in FULL_CALL[:len(script)]:
                        await call.say(sentence)
                    await call.say(words)
                    self.assertEqual(call.session.phase, "closing")
                    over = await call.finish()
                    self.assertEqual((over.reason, over.disposition), how)
                    self.assertEqual(len(call.answers()), 0 if reason == "erase" else len(script))

    async def test_delete_my_answers_during_the_goodbye(self):
        async with Call(*script_of(FULL_CALL)) as call:
            await call.agree()
            for words, _ in FULL_CALL:
                await call.say(words)
            await call.say("No.")
            await call.wait(2.0)
            await call.say_now("Wait, delete my answers.")
            end = await call.finish()
            self.assertEqual((end.reason, end.disposition), ("erased", "refusal"))
            self.assertEqual(call.answers(), {})
            self.assertEqual(call.caller.goodbye, {"reason": "erased"})

    async def test_a_lost_socket_that_comes_back(self):
        async with Call(*script_of(FULL_CALL[:2])) as call:
            await call.agree()
            await call.say("There are four of us.")
            await call.wait(1.0)
            call.socket.lose(1006)
            await call.wait(4.0)
            self.assertIsNone(call.end)
            await call.reconnect()
            await call.wait(1.5)
            self.assertEqual(call.last, text("main_shop"))
            await call.say("At the supermarket.")
            self.assertEqual(call.answers(), {"household_size": 4, "main_shop": "supermarket"})
            self.assertIn("The connection was lost for a moment.",
                          said_to_model(call.llm.requests[1]))

    async def test_words_replayed_by_twilio_after_a_reconnection(self):
        async with Call(*script_of(FULL_CALL[:2])) as call:
            await call.agree()
            await call.say("There are four of us.")
            await call.listen()
            call.socket.lose(1006)
            await call.wait(2.0)
            await call.reconnect()
            await call.wait(0.3)
            said = await call.say_now("At the supermarket.")
            self.assertTrue(said.endswith(text("food_spend_week")), said)

    async def test_a_lost_socket_that_never_comes_back(self):
        async with Call(*script_of(FULL_CALL[:1])) as call:
            await call.agree()
            await call.say("There are four of us.")
            call.socket.lose(1006)
            await call.wait(14.0)
            self.assertIsNone(call.end)
            await call.wait(2.0)
            self.assertEqual((call.end.reason, call.end.disposition), ("error", "breakoff"))

    async def test_the_server_stops(self):
        async with Call(*script_of(FULL_CALL[:1])) as call:
            await call.agree()
            await call.say("There are four of us.")
            call._acts()
            stopping = asyncio.ensure_future(call.session.stop("restart"))
            await call.idle()
            self.assertIn("our system is restarting", call.last)
            self.assertEqual(call.interview.disposition, "breakoff")   # before the last word
            end = await call.finish()
            await stopping
            self.assertEqual((end.reason, end.disposition), ("restart", "breakoff"))
            self.assertEqual(call.caller.goodbye, {"reason": "restart"})


class Languages(VoiceTestCase):
    async def test_a_french_call(self):
        async with Call(answer("household_size", 4, "quatre"),
                        answer("main_shop", "market", "au marché"),
                        language="fr") as call:
            self.assertIn("Je suis une intelligence artificielle", call.last)
            self.assertEqual(call.caller.cycles[1].lang, "en-US")    # "For English, press nine."
            self.assertEqual(await call.say("Oui, d'accord."),
                             f"Merci. {text('household_size', 'fr')}")
            await call.say("On est quatre.")
            said = await call.say("Au marché.")
            self.assertTrue(said.endswith(text("food_spend_week", "fr")), said)
            self.assertIn("The call is in French.", said_to_model(call.llm.requests[0]))

    async def test_the_last_answer_in_french_is_kept_in_full(self):
        words = ("quatre", "au marché", "cent vingt dollars", "plus cher", "non", "sept",
                 "C'est le riz.")
        steps = [s.id for s in Q.steps if s.id != "cut_first"]
        values = (4, "market", 120, "more", "no", 7, "words")
        script = [answer(s, v, w) for s, v, w in zip(steps, values, words)]
        async with Call(*script, language="fr") as call:
            await call.say("Oui.")
            for sentence in words:
                await call.say(sentence)
            self.assertEqual(call.answers()["hardest_food"], "C'est le riz.")
            self.assertEqual(call.events("caller.said")[-1]["text"], "C'est le riz.")
            self.assertTrue(call.last.endswith(
                "C'était la dernière question. Voulez-vous changer une réponse ? Oui ou non ?"), call.last)
            await call.say("Non, c'est tout.")
            self.assertEqual((await call.finish()).disposition, "complete")

    async def test_the_language_changes_in_the_middle(self):
        async with Call(answer("household_size", 4, "quatre"),
                        tool("switch_language", language="en"),
                        *[answer("main_shop", "market", "the market")] * 2, language="fr") as call:
            await call.say("Oui.")
            await call.say("Quatre.")
            said = await call.say("Can we do this in English?")
            self.assertEqual(said, f"Okay, let's go on in English. {text('main_shop')}")
            change = next(m for m in call.socket.sent if m["type"] == "language")
            self.assertEqual((change["ttsLanguage"], change["transcriptionLanguage"]),
                             ("en-US", "en-US"))
            self.assertIn("supermarket", change["hints"])
            self.assertEqual(call.events("call.language"), [{"language": "en"}])
            said = await call.cut_in("The market.", after=3.5)
            self.assertEqual(said, f"Let me finish the question. {text('main_shop')}")
            said = await call.say("The market.")
            self.assertTrue(said.endswith(text("food_spend_week")), said)
            self.assertEqual(call.interview.language, "en")
            self.assertEqual(call.interview.meta["languages"], ["fr", "en"])


class Simulator(unittest.TestCase):
    """scripts/voice_simulate.py: the same call, typed in a terminal."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "voice_simulate", ROOT / "scripts" / "voice_simulate.py")
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)

    def play(self, *arguments: str, typed: tuple[str, ...] = ()) -> tuple[int, str]:
        lines, written = iter(typed), []

        def ask(prompt: str) -> str:
            line = next(lines, None)
            if line is None:
                raise EOFError
            return line

        code = self.script.main(list(arguments), ask=ask, write=written.append)
        return code, "".join(written).replace("\n" + " " * 15, " ")

    def test_the_prepared_calls_are_complete(self):
        for name in self.script.DEMOS:
            with self.subTest(name):
                code, shown = self.play("--demo", name)
                self.assertEqual(code, 0, shown)
                self.assertIn("completed, complete:", shown)

    def test_a_typed_call(self):
        code, shown = self.play(typed=(
            "Yes.", "", "/help", "four", "/wait 9", "/cut 2 the market", "/drop 3", "ninety",
            "/cough", "/down", "/key 1", "maybe", "/up", "no", "delete my answers", "too late"))
        self.assertEqual(code, 0, shown)
        for text in ("/cough", "= consent given (voice)", "= household_size: 4 (voice)",
                     "Are you still there?", "they had heard:", "= main_shop: open-air market",
                     "the connection is lost for 3 s", "= price_change: more (dtmf)",
                     "I had a small technical problem", "= every answer is deleted", "erased, "):
            self.assertIn(text, shown)
        self.assertNotIn("too late", shown)

    def test_the_end_of_the_lines_is_a_hang_up(self):
        code, shown = self.play("--lang", "fr", "--no-model", "--log", typed=("Oui.", "quatre"))
        self.assertEqual(code, 0, shown)
        self.assertIn("hangup, ", shown)
        self.assertIn("Requests to the model: 0.", shown)

    def test_nothing_is_sent_without_a_yes(self):
        with mock.patch("ndara.voice.agent.AnthropicLLM", side_effect=AssertionError("a client")), \
                mock.patch.dict("os.environ", {"NDARA_PUBLIC_URL": "http://127.0.0.1"}, clear=True):
            for typed in ((), ("no",), ("",)):
                self.assertEqual(self.play("--real-model", typed=typed), (1, "Nothing was sent.\n"))
            with mock.patch.dict("os.environ", {"NDARA_VOICE_EFFORT": "a-secret"}):
                code, shown = self.play("--real-model", typed=("yes",))
        self.assertEqual(code, 2)
        self.assertIn("NDARA_VOICE_EFFORT", shown)
        self.assertNotIn("a-secret", shown)

    def test_real_time_goes_by_while_the_real_model_works(self):
        class Slow(FakeLLM):
            @asynccontextmanager
            async def stream(self, request):
                async with super().stream(request) as events:
                    await asyncio.sleep(0.3)
                    yield events

        client = Slow(*script_of(FULL_CALL[:2]))
        paid = self.script.PaidModel(client), {"filler_ms": 100, "model": "claude-opus-5-6"}
        written: list[str] = []
        words = ["Yes.", "There are four of us.", "At the supermarket."]
        call = asyncio.run(self.script.play(words, written.append, paid=paid))
        self.assertEqual((len(client.prewarms), client.problems), (1, []))
        self.assertIn("One moment.", "".join(written))
        self.assertIn(" USD.", "".join(written))
        times = [t["model_ms"] for t in call.events("turn.latency") if t["path"] == "llm"]
        self.assertTrue(all(250 < ms < 3000 for ms in times), times)

    def test_the_real_model_is_left_alone_while_it_is_down(self):
        client = FakeLLM(*script_of(FULL_CALL[:2]))
        lines = ["Yes.", "There are four of us.", "/down", "Perhaps.", "/up", "At the supermarket."]
        call = asyncio.run(self.script.play(lines, lambda shown: None,
                                            paid=(self.script.PaidModel(client), {})))
        self.assertEqual([a["step_id"] for a in call.events("answer.recorded")],
                         ["household_size", "main_shop"])
        self.assertEqual((len(client.requests), client.problems), (2, []))
        self.assertGreater(len(call.llm.requests), 2)          # the others went nowhere


if __name__ == "__main__":
    unittest.main()
