"""The agent: what the model is told, what is kept, and what happens when a request goes wrong.

The last part drives the real Anthropic SDK over a fake HTTP transport: no network and no key. It
is skipped when the package is not installed.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import sys
import unittest
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from voice_fakes import (  # noqa: E402
    USAGE,
    FakeLLM,
    Gate,
    VoiceTestCase,
    _reply,
    answer,
    call_block,
    food_pulse,
    make_settings,
    request_problems,
    says,
)

from ndara.voice.agent import AnthropicLLM, History, InterviewAgent  # noqa: E402
from ndara.voice.prompts import APP_NOTE_OPENING, app_note, system_blocks  # noqa: E402
from ndara.voice.tools import TOOLS  # noqa: E402
from ndara.voice.types import (  # noqa: E402
    LLMError,
    Reply,
    ReplyFailed,
    SpeechDelta,
    StillWorking,
    ToolCall,
    ToolStarted,
    Usage,
)

try:
    import anthropic
    import httpx2
except ImportError:
    anthropic = httpx2 = None

Q = food_pulse()
NOTE = APP_NOTE_OPENING + "\n"


# --------------------------------------------------------------------------
# The system prompt
# --------------------------------------------------------------------------

class SystemPrompt(unittest.TestCase):
    def setUp(self):
        self.blocks = system_blocks(Q)
        self.text = "\n".join(b["text"] for b in self.blocks)

    def test_it_is_the_same_for_every_call(self):
        self.assertEqual(json.dumps(self.blocks), json.dumps(system_blocks(food_pulse())))
        self.assertEqual([b.get("cache_control") for b in self.blocks],
                         [None, {"type": "ephemeral"}])
        self.assertNotRegex(self.text, r"\b20\d\d\b")   # no date

    def test_it_holds_the_whole_survey(self):
        for step in Q.steps:
            with self.subTest(step.id):
                for lang in ("en", "fr"):
                    self.assertIn(step.prompt(lang), self.text)
                    self.assertIn(step.why_for(lang), self.text)
                for option in step.options:
                    self.assertIn(f"- {option.code}: ", self.text)

    def test_it_says_what_each_question_accepts(self):
        for lines in ("## 1. household_size: a number from 1 to 20\nen: How many",
                      "## 2. main_shop: a choice\nen: Where",
                      "## 3. food_spend_week: a number from 0 to 3000, in dollars\nen: About",
                      "## 6. cut_first: a choice\nAsked only if ate_less is yes.\nen: What",
                      "## 7. veg_days: a number from 0 to 7, in days\nen: On how",
                      "## 8. hardest_food: open, answer words\nen: Last one"):
            with self.subTest(lines):
                self.assertIn(lines, self.text)
        for step in Q.steps:                           # five ways to say it, in each language
            for option in step.options if step.type in ("single_choice", "yes_no") else ():
                labels = [", ".join(option.labels[lang][:5]) for lang in ("en", "fr")]
                self.assertIn(f"\n- {option.code}: {' / '.join(labels)}\n", self.text)
        week = Q.step("veg_days")
        self.assertIn('\nen, without a number: "every day" is 7, ', self.text)
        self.assertIn(f"\nReason. en: {week.why_for('en')} fr: {week.why_for('fr')}\n", self.text)
        self.assertEqual(self.text.count("Asked only if"), 1)
        self.assertEqual(self.text.count("en, without a number: "),
                         sum(bool((step.number_phrases or {}).get("en")) for step in Q.steps))

    def test_a_survey_with_less_in_it(self):
        """One language, no reason, no maximum, and a condition that is not a simple one."""
        def step(name: str, **fields: Any) -> Any:
            given = {"id": name, "type": "numeric", "min": None, "max": None, "unit": "",
                     "ask_if": None, "options": [], "number_phrases": None,
                     "prompt": lambda lang: f"{name}?", "why_for": lambda lang: "", **fields}
            return SimpleNamespace(**given)

        survey = SimpleNamespace(title_for=lambda lang: "Small", languages=["en"], steps=[
            step("age", min=0), step("rooms", max=9, ask_if={"step": "age", "one_of": [1, 2]})])
        text = system_blocks(survey)[1]["text"]        # type: ignore[arg-type]
        self.assertTrue(text.endswith(
            "## 1. age: a number\nen: age?\n\n"
            "## 2. rooms: a number\nAsked only in some cases.\nen: rooms?"), text)

    def test_every_tool_it_names_exists(self):
        names = {t["name"] for t in TOOLS}
        named = set(re.findall(r"\b(?:record|correct|explain|repeat|switch|end)_[a-z]+\b",
                               self.blocks[0]["text"]))
        self.assertEqual(named, names)

    def test_it_can_be_read_aloud_nowhere_but_teaches_to_speak(self):
        # Rules that the design asks for (section 11.1), whatever their wording.
        for idea in ("You are software", "word for word", "numbers in words", "Stay neutral",
                     "unless a tool result has said so", "Never ask for a name",
                     "emergency number"):
            with self.subTest(idea):
                self.assertIn(idea, self.text)

    def test_the_facts_begin_with_the_documented_sentence(self):
        self.assertEqual(app_note(["One.", "Two."]), NOTE + "One.\nTwo.")


# --------------------------------------------------------------------------
# The history
# --------------------------------------------------------------------------

def spoken(text: str) -> Reply:
    return _reply([{"type": "text", "text": text}], "end_turn")


class TheHistory(unittest.TestCase):
    def setUp(self):
        self.history = History()

    def turn(self, *words: str, facts: tuple[str, ...] = (), reply: Reply | None = None) -> Reply:
        for text in words:
            self.history.add_words(text)
        self.history.set_facts(facts)
        reply = reply or spoken("I am software.")
        self.history.commit(reply)
        return reply

    def test_nothing_to_say_at_first(self):
        self.assertEqual((self.history.messages(), self.history.can_ask()), ([], False))
        self.history.set_facts(["The call is in English."])
        self.history.add_words("   ")
        self.assertEqual((self.history.messages(), self.history.can_ask()), ([], False))
        with self.assertRaises(ValueError):
            self.history.commit(spoken("Hello."))

    def test_an_open_turn(self):
        self.history.add_words("four")
        self.history.add_words("no, five")
        self.history.set_facts(["The app asked household_size."])
        self.assertEqual(self.history.messages(), [
            {"role": "user", "content": [{"type": "text", "text": "four"},
                                         {"type": "text", "text": "no, five"}]},
            {"role": "system", "content": NOTE + "The app asked household_size."}])
        self.assertEqual(self.history.committed, ())

    def test_what_is_committed_never_changes(self):
        reply = self.turn("who are you?", facts=("The call is in English.",))
        before = copy.deepcopy(self.history.committed)
        self.assertEqual([m["role"] for m in before], ["user", "system", "assistant"])
        self.assertEqual(before[-1]["content"], list(reply.content))   # with its thinking
        self.history.add_words("four")
        self.history.set_facts(["A fact."])
        self.history.set_facts(["Another one."])
        self.assertEqual(self.history.committed, before)
        self.assertEqual(self.history.messages()[:3], list(before))
        self.assertEqual(self.history.messages()[-1]["content"], NOTE + "Another one.")

    def test_a_failed_request_leaves_the_turn_open(self):
        self.history.add_words("four")
        self.history.set_facts(["One."])
        self.history.messages()                        # sent, and lost
        self.turn("four, I said", facts=("One.", "Two."))
        self.assertEqual([b["text"] for b in self.history.committed[0]["content"]],
                         ["four", "four, I said"])
        self.assertEqual(self.history.committed[1]["content"], NOTE + "One.\nTwo.")

    def test_a_result_comes_before_the_next_words(self):
        call = call_block("record_answer", step_id="household_size", answer="4", heard="four")
        self.turn("four", reply=_reply([call], "tool_use"))
        self.history.add_result(call["id"], "Recorded: household_size = 4.")
        self.assertFalse(self.history.can_ask())       # nobody waits for an answer
        self.history.add_words("sorry, five")
        self.assertTrue(self.history.can_ask())
        self.assertEqual(self.history.messages()[-1], {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call["id"],
             "content": "Recorded: household_size = 4."},
            {"type": "text", "text": "sorry, five"}]})

    def test_a_result_that_needs_the_model_can_be_sent_alone(self):
        call = call_block("record_answer", step_id="household_size", answer="9", heard="nine")
        self.turn("four", reply=_reply([call], "tool_use"))
        self.history.add_result(call["id"], "Nothing was recorded.", is_error=True,
                                needs_model=True)
        self.assertTrue(self.history.can_ask())
        self.assertIs(self.history.messages()[-1]["content"][0]["is_error"], True)
        self.history.commit(spoken("Did you say nine?"))
        self.assertFalse(self.history.can_ask())

    def test_after_a_refusal_the_words_go_and_the_result_stays(self):
        call = call_block("record_answer", step_id="household_size", answer="4", heard="four")
        self.turn("four", reply=_reply([call], "tool_use"))
        self.history.add_result(call["id"], "Recorded: household_size = 4.")
        self.history.add_words("something the filters stop")
        self.history.drop_words()
        self.assertFalse(self.history.can_ask())
        self.history.add_words("supermarket")
        self.assertEqual([b["type"] for b in self.history.messages()[-1]["content"]],
                         ["tool_result", "text"])
        self.assertNotIn("filters", json.dumps(self.history.messages()))

    def test_the_part_that_was_heard_of_a_reply_that_never_ended(self):
        self.history.add_words("four")
        self.history.set_facts(["The app asked household_size."])
        self.history.commit_heard(" So that makes ")
        self.assertEqual(self.history.committed, (
            {"role": "user", "content": [{"type": "text", "text": "four"}]},
            {"role": "system", "content": NOTE + "The app asked household_size."},
            {"role": "assistant", "content": [{"type": "text", "text": "So that makes"}]}))
        self.assertFalse(self.history.can_ask())
        for text in ("", "  ", "Nothing was asked."):  # nothing was heard, then no turn is open
            self.history.commit_heard(text)
        self.assertEqual(len(self.history.committed), 3)
        self.turn("no, five")
        self.assertEqual([m["role"] for m in self.history.committed],
                         ["user", "system", "assistant", "user", "assistant"])

    def test_after_a_fallback_only_the_text_of_the_first_model_goes_back(self):
        thinking = {"type": "thinking", "thinking": "", "signature": "abc"}
        lost_call = call_block("record_answer", step_id="household_size")
        kept_call = call_block("record_answer", step_id="household_size", answer="4", heard="four")
        change = {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}}
        text = {"type": "text", "text": "Okay. "}
        content = (thinking, text, lost_call, change, thinking, kept_call)
        self.turn("four", reply=Reply(content, "Okay. ", ToolCall(kept_call["id"], "", {}), (),
                                      "tool_use", USAGE, "b", True))
        self.assertEqual(self.history.committed[-1]["content"], [text, change, thinking, kept_call])


# --------------------------------------------------------------------------
# One conversation with the model
# --------------------------------------------------------------------------

class Conversation(VoiceTestCase):
    def agent(self, *script: Any, words: str = "four", **settings: Any) -> InterviewAgent:
        self.llm = FakeLLM(*script)
        agent = InterviewAgent(self.llm, Q, make_settings(**settings), tools=TOOLS)
        if words:
            agent.history.add_words(words)
        return agent

    async def events(self, agent: InterviewAgent) -> list[Any]:
        return [event async for event in agent.reply()]


class Requests(Conversation):
    async def test_the_request_is_the_one_of_the_design(self):
        agent = self.agent(answer("household_size", 4, "four"))
        agent.history.set_facts(["The app asked household_size."])
        await self.events(agent)
        request = dict(self.llm.requests[0])
        self.assertEqual(request.pop("system"), system_blocks(Q))
        self.assertEqual(request.pop("tools"), list(TOOLS))
        self.assertEqual(request.pop("messages"), agent.history.messages())
        self.assertEqual(request, {
            "model": "claude-opus-5-6", "max_tokens": 1500,
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            "output_config": {"effort": "low"}, "betas": ["server-side-fallback-2026-07-01"],
            "fallbacks": "default", "cache_control": {"type": "ephemeral"}})

    async def test_at_most_four_places_ask_for_the_cache(self):
        text = json.dumps(self.agent().request())
        self.assertLessEqual(text.count("cache_control"), 4)

    async def test_the_pre_warm_writes_the_same_cache(self):
        agent = self.agent()
        self.assertEqual(await agent.prewarm(), Usage(input_tokens=2, cache_write_tokens=4000))
        warm, real = self.llm.prewarms[0], agent.request()
        self.assertEqual(warm["max_tokens"], 0)
        self.assertEqual(warm["messages"], [{"role": "user", "content": "Hello."}])
        self.assertEqual(set(real) - set(warm), {"fallbacks", "cache_control"})
        for name in ("model", "system", "tools", "tool_choice", "output_config", "betas"):
            with self.subTest(name):
                self.assertEqual(warm[name], real[name])

    async def test_a_pre_warm_that_fails_is_only_logged(self):
        agent = self.agent()
        self.llm.prewarm_result = LLMError("overloaded", "OverloadedError 529")
        with self.assertLogs("ndara.voice.agent", "WARNING") as log:
            self.assertIsNone(await agent.prewarm())
        self.assertIn("overloaded", log.output[0])

    async def test_the_words_that_come_later_are_for_the_next_request(self):
        agent = self.agent(answer("household_size", 4, "four"))
        events = agent.reply()
        agent.history.add_words("and my mother")
        _ = [event async for event in events]
        self.assertEqual([b["text"] for b in self.llm.requests[0]["messages"][0]["content"]],
                         ["four"])

    async def test_nothing_to_ask(self):
        with self.assertRaises(ValueError):
            self.agent(words="").reply()


class Replies(Conversation):
    async def test_a_tool_call(self):
        agent = self.agent(answer("household_size", 4, "four"))
        started, reply = await self.events(agent)
        self.assertEqual(started, ToolStarted("record_answer"))
        self.assertEqual(reply.tool_call.input["answer"], "4")
        self.assertEqual(agent.history.committed, ())   # the session decides

    async def test_spoken_words_come_one_after_the_other(self):
        first, second, reply = await self.events(self.agent(says("I am ", "software.")))
        self.assertEqual((first, second), (SpeechDelta("I am "), SpeechDelta("software.")))
        self.assertEqual(reply.text, "I am software.")

    async def test_one_silent_retry_for_a_lost_connection(self):
        for reason in ("connection", "incomplete"):
            for before in ([], [SpeechDelta(" ")], [ToolStarted("record_answer")]):
                with self.subTest(reason=reason, before=before), self.assertNoContentLogged():
                    agent = self.agent([*before, LLMError(reason)], answer("veg_days", 4, "four"))
                    events = await self.events(agent)
                    self.assertIsInstance(events[-1], Reply)
                    self.assertEqual(self.llm.requests[0], self.llm.requests[1])
                    self.assertFalse(any(isinstance(e, ReplyFailed) for e in events))

    async def test_no_second_retry(self):
        with self.assertNoContentLogged():
            events = await self.events(self.agent(LLMError("connection"), LLMError("connection")))
        self.assertEqual(events, [ReplyFailed("connection")])
        self.assertEqual(len(self.llm.requests), 2)

    async def test_no_retry_for_the_other_failures(self):
        for reason in ("timeout", "overloaded", "api_error"):
            with self.subTest(reason), self.assertNoContentLogged():
                self.assertEqual(await self.events(self.agent(LLMError(reason))),
                                 [ReplyFailed(reason)])

    async def test_no_retry_once_something_was_said(self):
        agent = self.agent([SpeechDelta("Well, "), LLMError("connection")])
        with self.assertNoContentLogged():
            self.assertEqual(await self.events(agent),
                             [SpeechDelta("Well, "), ReplyFailed("connection")])
        self.assertEqual(len(self.llm.requests), 1)

    async def test_a_model_that_says_nothing_for_too_long(self):
        for before in ([], [SpeechDelta("Well, ")]):
            with self.subTest(before=before), self.assertNoContentLogged():
                agent = self.agent([*before, Gate()], llm_timeout_s=0.02)
                self.assertEqual(await self.events(agent), [*before, ReplyFailed("timeout")])
                self.assertEqual(self.llm.dropped, 1)   # the request was closed

    async def steady(self, event: Any, **settings: Any) -> list[Any]:
        """The reply to a model that sends this event every 50 ms, six times, then ends."""
        class Steady:
            @asynccontextmanager
            async def stream(self, request: dict[str, Any]) -> AsyncIterator[Any]:
                async def events() -> AsyncIterator[Any]:
                    for _ in range(6):
                        await asyncio.sleep(0.05)
                        yield event
                    yield spoken("so so so so so so")

                yield events()

        agent = InterviewAgent(Steady(), Q, make_settings(**settings), tools=TOOLS)
        agent.history.add_words("four")
        return await self.events(agent)

    async def test_a_long_reply_is_not_a_slow_one(self):
        # Each event comes in time, their sum does not.
        events = await self.steady(SpeechDelta("so "), llm_timeout_s=0.2)
        self.assertEqual(len(events), 7)
        self.assertIsInstance(events[-1], Reply)

    async def test_a_model_that_thinks_for_long_is_at_work(self):
        reply, = await self.steady(StillWorking(), llm_timeout_s=0.2)
        self.assertIsInstance(reply, Reply)

    async def test_but_it_cannot_think_for_ever(self):
        with self.assertLogs("ndara.voice.agent", "WARNING") as log:
            self.assertEqual(await self.steady(StillWorking(), llm_timeout_s=0.1,
                                               llm_total_s=0.18), [ReplyFailed("timeout")])
        self.assertIn("no complete reply in 0.18 s", log.output[0])

    async def test_the_retry_has_no_time_of_its_own(self):
        agent = self.agent([LLMError("connection")], [Gate()], llm_timeout_s=5.0, llm_total_s=0.05)
        with self.assertNoContentLogged(lines=2):
            self.assertEqual(await self.events(agent), [ReplyFailed("timeout")])
        self.assertEqual(len(self.llm.requests), 2)

    async def test_what_is_not_a_usable_reply(self):
        call = call_block("record_answer", step_id="household_size", answer="4", heard="four")
        text = {"type": "text", "text": "I am sof"}
        cases = [("refusal", [], "refusal"), ("refusal", [text], "refusal"),
                 ("max_tokens", [text], "incomplete"), ("max_tokens", [call], "incomplete"),
                 ("end_turn", [], "incomplete"), ("end_turn", [{"type": "text", "text": " "}],
                                                  "incomplete"),
                 ("tool_use", [text], "incomplete"), ("pause_turn", [text], "incomplete"),
                 ("model_context_window_exceeded", [text], "incomplete"), ("", [], "incomplete")]
        for stop, blocks, reason in cases:
            with self.subTest(stop=stop, blocks=blocks), self.assertNoContentLogged(
                    lines=int(reason == "incomplete")):
                events = await self.events(self.agent([_reply(blocks, stop)]))
                self.assertEqual(events, [ReplyFailed(reason, USAGE)])   # still to be paid

    async def test_closing_the_reply_cancels_the_request(self):
        agent = self.agent([SpeechDelta("Well, "), Gate()])
        events = agent.reply()
        self.assertEqual(await anext(events), SpeechDelta("Well, "))
        await events.aclose()
        self.assertEqual(self.llm.dropped, 1)

    async def test_the_whole_exchange_is_one_the_api_accepts(self):
        agent = self.agent(answer("household_size", 4, "four"), says("I am software."),
                           words="four")
        reply = (await self.events(agent))[-1]
        agent.history.commit(reply)
        agent.history.add_result(reply.tool_call.id, "Recorded: household_size = 4.")
        agent.history.add_words("who are you?")
        await self.events(agent)
        self.assertEqual(self.llm.problems, [])

    @contextmanager
    def assertNoContentLogged(self, *, lines: int = 1) -> Iterator[None]:
        """The log says what failed, never what was said."""
        with (self.assertLogs("ndara.voice.agent", "WARNING") if lines
              else self.assertNoLogs("ndara.voice.agent")) as log:
            yield
        if lines:
            for words in ("four", "Well", "sof", "record_answer"):
                self.assertNotIn(words, "\n".join(log.output))


class TheChecksThemselves(unittest.TestCase):
    """`request_problems` guards every other test, so it must see what the API would refuse."""

    def test_a_good_request_has_no_problem(self):
        self.assertEqual(request_problems(self.request()), [])

    def request(self) -> dict[str, Any]:
        agent = InterviewAgent(FakeLLM(), Q, make_settings(), tools=TOOLS)
        call = call_block("record_answer", step_id="household_size", answer="4", heard="four")
        agent.history.add_words("four")
        agent.history.set_facts(["The app asked household_size."])
        agent.history.commit(_reply([call], "tool_use"))
        agent.history.add_result(call["id"], "Recorded.")
        agent.history.add_words("market")
        return copy.deepcopy(agent.request())

    def test_bad_requests_are_seen(self):
        def no_result(messages):
            del messages[-1]["content"][0]

        def result_after_words(messages):
            messages[-1]["content"].reverse()

        def two_users(messages):
            messages.append({"role": "user", "content": [{"type": "text", "text": "hi"}]})

        def prefill(messages):
            messages.append({"role": "assistant", "content": [{"type": "text", "text": "I"}]})

        def bare_note(messages):
            messages[1]["content"] = "The app asked household_size."

        def a_number(messages):
            messages[-1]["content"][-1]["text"] = "my number is 12025550123"

        for change in (no_result, result_after_words, two_users, prefill, bare_note, a_number):
            with self.subTest(change.__name__):
                request = self.request()
                change(request["messages"])
                self.assertNotEqual(request_problems(request), [])

    def test_a_rewritten_history_is_seen(self):
        first, second = self.request(), self.request()
        first["messages"] = first["messages"][:2]
        second["messages"][:2] = copy.deepcopy(first["messages"])
        self.assertEqual(request_problems(second, [first]), [])
        second["messages"][0]["content"][0]["text"] = "five"
        self.assertIn("the history was rewritten", request_problems(second, [first]))


# --------------------------------------------------------------------------
# The real SDK over a fake transport
# --------------------------------------------------------------------------

def _start(model: str = "claude-opus-5-6") -> dict[str, Any]:
    return {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 1, "cache_read_input_tokens": 3000,
                  "cache_creation_input_tokens": 40}}}


def _block(index: int, block: dict[str, Any], *deltas: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"type": "content_block_start", "index": index, "content_block": block},
            *({"type": "content_block_delta", "index": index, "delta": d} for d in deltas),
            {"type": "content_block_stop", "index": index}]


def _text(index: int, *pieces: str) -> list[dict[str, Any]]:
    return _block(index, {"type": "text", "text": ""},
                  *({"type": "text_delta", "text": p} for p in pieces))


def _tool(index: int, *pieces: str) -> list[dict[str, Any]]:
    return _block(index, {"type": "tool_use", "id": f"toolu_{index}", "name": "record_answer",
                          "input": {}},
                  *({"type": "input_json_delta", "partial_json": p} for p in pieces))


def _end(stop: str, **usage: Any) -> list[dict[str, Any]]:
    return [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
             "usage": {"output_tokens": 30, **usage}}, {"type": "message_stop"}]


THINKING = _block(0, {"type": "thinking", "thinking": "", "signature": ""},
                  {"type": "signature_delta", "signature": "abc=="})
FOUR = ('{"step_id": "house', 'hold_size", "answer": "4", "heard": "four"}')


@unittest.skipIf(anthropic is None, "the anthropic package is not installed")
class TheSdk(VoiceTestCase):
    def llm(self, *answers: Any, **settings: Any) -> AnthropicLLM:
        """A client whose requests get these answers in turn: SSE events, a whole response, or an
        exception."""
        self.requests: list[Any] = []
        queue = list(answers)

        class Body(httpx2.AsyncByteStream):
            def __init__(self, events: list[Any]) -> None:
                self.events, self.closed = events, False

            async def __aiter__(self):
                for event in self.events:
                    if isinstance(event, (float, int)):
                        await asyncio.sleep(event)
                    elif isinstance(event, Exception):
                        raise event
                    elif isinstance(event, bytes):
                        yield event
                    else:
                        yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()

            async def aclose(self) -> None:
                self.closed = True

        def handler(request: Any) -> Any:
            self.requests.append(request)
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            if not isinstance(reply, list):
                return reply
            self.body = Body(reply)
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   stream=self.body)

        web = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        self.addAsyncCleanup(web.aclose)
        settings = {"anthropic_api_key": "test-key", "llm_timeout_s": 0.5, **settings}
        with mock.patch.object(anthropic, "DefaultAsyncHttpxClient", return_value=web) as clients:
            llm = AnthropicLLM(make_settings(**settings))
        self.limits = clients.call_args.kwargs["limits"]
        return llm

    async def play(self, *answers: Any, **settings: Any) -> list[Any]:
        self.agent = InterviewAgent(self.llm(*answers, **settings), Q, make_settings(**settings),
                                    tools=TOOLS)
        self.agent.history.add_words("four of us")
        self.agent.history.set_facts(["The app asked household_size."])
        return [event async for event in self.agent.reply()]

    async def test_the_request_on_the_wire(self):
        await self.play([_start(), *THINKING, *_tool(1, *FOUR), *_end("tool_use")])
        request, = self.requests
        self.assertEqual(str(request.url).split("?")[0], "https://api.anthropic.com/v1/messages")
        self.assertEqual(request.headers["anthropic-beta"], "server-side-fallback-2026-07-01")
        body = json.loads(request.content)
        self.assertEqual({k: v for k, v in self.agent.request().items() if k != "betas"},
                         {k: v for k, v in body.items() if k != "stream"})
        self.assertIs(body["stream"], True)
        self.assertTrue(all(t["eager_input_streaming"] for t in body["tools"]))

    async def test_the_connection_outlives_a_question_and_its_answer(self):
        self.llm()
        self.assertEqual(self.limits.keepalive_expiry, 300)
        self.assertLessEqual(self.limits.max_keepalive_connections, self.limits.max_connections)

    async def test_thinking_gives_signs_of_life(self):
        begin, *end = THINKING
        alive = {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "thinking_delta", "thinking": ""}}
        slow = [_start(), begin, *[0.1, alive] * 5, *end, *_tool(1, *FOUR), *_end("tool_use")]
        events = await self.play(slow, llm_timeout_s=0.25)
        self.assertEqual([type(e) for e in events], [ToolStarted, Reply])
        with self.assertLogs("ndara.voice.agent", "WARNING"):
            self.assertEqual(await self.play(slow, llm_timeout_s=0.25, llm_total_s=0.3),
                             [ReplyFailed("timeout")])
        self.assertTrue(self.body.closed)

    async def test_a_tool_call_goes_back_as_it_came(self):
        started, reply = await self.play([_start(), *THINKING, *_tool(1, *FOUR),
                                          *_end("tool_use")])
        self.assertEqual(started, ToolStarted("record_answer"))
        self.assertEqual(reply.tool_call, ToolCall("toolu_1", "record_answer", {
            "step_id": "household_size", "answer": "4", "heard": "four"}))
        self.assertEqual((reply.usage, reply.model, reply.fallback),
                         (Usage(12, 30, 3000, 40), "claude-opus-5-6", False))
        self.agent.history.commit(reply)
        self.assertEqual(self.agent.history.committed[-1]["content"], [
            {"type": "thinking", "thinking": "", "signature": "abc=="},
            {"type": "tool_use", "id": "toolu_1", "name": "record_answer",
             "input": reply.tool_call.input}])

    async def test_the_words_are_passed_on_as_they_come(self):
        *words, reply = await self.play([_start(), *_text(0, "I am ", "software."),
                                         *_end("end_turn")])
        self.assertEqual(words, [SpeechDelta("I am "), SpeechDelta("software.")])
        self.assertEqual((reply.text, reply.tool_call), ("I am software.", None))

    async def test_words_that_come_a_second_time_are_not_spoken_again(self):
        first, twice, *rest = _text(0, "I am ", "I am ", "software.")[1:]
        *words, _ = await self.play([_start(), _text(0)[0], first, {**twice, "replayed": True},
                                     *rest, *_end("end_turn")])
        self.assertEqual(words, [SpeechDelta("I am "), SpeechDelta("software.")])

    async def test_two_calls_in_one_reply(self):
        *_, reply = await self.play([_start(), *_tool(0, *FOUR), *_tool(1, *FOUR), *_tool(2, *FOUR),
                                     *_end("tool_use", iterations=[{
                                         "type": "message", "model": "claude-opus-5-6",
                                         "input_tokens": 12, "output_tokens": 30,
                                         "cache_read_input_tokens": 3000,
                                         "cache_creation_input_tokens": 40,
                                         "cache_creation": None}])])
        self.assertEqual((reply.tool_call.id, reply.extra_tool_ids),
                         ("toolu_0", ("toolu_1", "toolu_2")))
        self.assertEqual((reply.fallback, reply.usage), (False, Usage(12, 30, 3000, 40)))

    async def test_a_reply_cut_at_the_token_limit(self):
        with self.assertLogs("ndara.voice.agent", "WARNING"):
            events = await self.play([_start(), *_tool(0, FOUR[0]), *_end("max_tokens")])
        self.assertEqual(events[-1], ReplyFailed("incomplete", Usage(12, 30, 3000, 40)))
        self.assertEqual(len(self.requests), 1)        # asking again would end in the same way

    async def test_another_model_finishes_the_reply(self):
        def attempt(kind: str, out: int) -> dict[str, Any]:
            return {"type": kind, "model": "claude-opus-4-8", "input_tokens": 10,
                    "output_tokens": out, "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 0, "cache_creation": None}

        change = {"type": "fallback", "from": {"model": "claude-opus-5-6"},
                  "to": {"model": "claude-opus-4-8"},
                  "trigger": {"type": "refusal", "category": "cyber", "explanation": None}}
        events = await self.play([
            _start(), *THINKING, *_text(1, "Okay. "),
            *_tool(2, '{"step_id": "house'),           # the first model stopped in the middle
            *_block(3, change), *_tool(4, *FOUR),
            *_end("tool_use", iterations=[attempt("message", 5),
                                          attempt("fallback_message", 7)])])
        reply = events[-1]
        self.assertIsInstance(reply, Reply, events)
        self.assertEqual((reply.fallback, reply.text, reply.tool_call.id),
                         (True, "Okay. ", "toolu_4"))
        self.assertEqual(reply.usage, Usage(20, 12, 200, 0))   # both attempts are paid for
        self.agent.history.commit(reply)
        self.assertEqual([b["type"] for b in self.agent.history.committed[-1]["content"]],
                         ["text", "fallback", "tool_use"])

    async def test_a_refusal(self):
        events = await self.play([_start(), *_end("refusal")])
        self.assertEqual(events, [ReplyFailed("refusal", Usage(12, 30, 3000, 40))])
        self.assertEqual(len(self.requests), 1)

    async def test_a_tool_call_cut_in_the_middle_is_never_run(self):
        cut = [_start(), *_tool(0, FOUR[0]), *_end("tool_use")]
        whole = [_start(), *_tool(0, *FOUR), *_end("tool_use")]
        with self.assertLogs("ndara.voice.agent", "WARNING") as log:
            self.assertIsInstance((await self.play(cut, whole))[-1], Reply)
            self.assertEqual((await self.play(cut, cut))[-1], ReplyFailed("incomplete"))
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("house", "\n".join(log.output))

    async def test_a_connection_that_breaks(self):
        lost = httpx2.ReadError("four of us")
        cases = {
            "no connection": ([httpx2.ConnectError("no route")] * 2, "connection", 2),
            "before a word": ([[_start(), lost]] * 2, "connection", 2),
            "after a word": ([[_start(), *_text(0, "Well, ")[:2], lost]], "connection", 1),
            "slow to connect": ([httpx2.ConnectTimeout("slow")], "timeout", 1),
            "silent for long": ([[_start(), 9.0]], "timeout", 1),
            "not even SSE": ([[b"event: message_start\ndata: {not json\n\n"]] * 2,
                             "incomplete", 2),
        }
        for name, (answers, reason, requests) in cases.items():
            with self.subTest(name), self.assertLogs("ndara.voice.agent", "WARNING") as log:
                events = await self.play(*answers)
                self.assertEqual(events[-1], ReplyFailed(reason))
                self.assertEqual(len(self.requests), requests)
                self.assertNotIn("four of us", "\n".join(log.output))
        self.assertTrue(self.body.closed)

    async def test_an_error_of_the_api(self):
        def error(status: int, kind: str) -> Any:
            return httpx2.Response(status, json={"type": "error", "error": {
                "type": kind, "message": "it quotes four of us"}})

        cases = [(429, "rate_limit_error", "overloaded"), (529, "overloaded_error", "overloaded"),
                 (503, "api_error", "overloaded"), (500, "api_error", "api_error"),
                 (400, "invalid_request_error", "api_error"),
                 (401, "authentication_error", "api_error")]
        for status, kind, reason in cases:
            with self.subTest(status), self.assertLogs("ndara.voice.agent", "WARNING") as log:
                self.assertEqual(await self.play(error(status, kind)), [ReplyFailed(reason)])
                self.assertEqual(len(self.requests), 1)     # the SDK does not retry by itself
                self.assertIn(str(status), log.output[0])
                self.assertNotIn("four of us", log.output[0])

    async def test_an_overload_in_the_middle_of_a_stream(self):
        busy = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
        with self.assertLogs("ndara.voice.agent", "WARNING"):
            self.assertEqual(await self.play([_start(), busy]), [ReplyFailed("overloaded")])

    async def test_a_reply_that_is_not_wanted_any_more_closes_the_connection(self):
        agent = InterviewAgent(self.llm([_start(), *_text(0, "Well, ")[:2], 30.0]), Q,
                               make_settings(), tools=TOOLS)
        agent.history.add_words("four")
        events = agent.reply()
        self.assertEqual(await anext(events), SpeechDelta("Well, "))
        await events.aclose()
        self.assertTrue(self.body.closed)

    async def test_the_pre_warm(self):
        def warm() -> Any:
            return httpx2.Response(200, json={
                **_start()["message"], "stop_reason": "max_tokens",
                "usage": {"input_tokens": 3, "output_tokens": 0, "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 4000}})

        broken = httpx2.Response(529, json={"type": "error", "error": {
            "type": "overloaded_error", "message": "Overloaded"}})
        llm = self.llm(broken, warm(), [_start(), *_text(0, "Hello."), *_end("end_turn")], warm())
        agent = InterviewAgent(llm, Q, make_settings(), tools=TOOLS)
        with self.assertLogs("ndara.voice.agent", "WARNING"):
            self.assertIsNone(await agent.prewarm())
        with mock.patch("ndara.voice.agent.time.monotonic", lambda: now):
            now = 1000.0
            self.assertEqual(await agent.prewarm(), Usage(3, 0, 0, 4000))   # a failure is not fresh
            body = json.loads(self.requests[1].content)
            self.assertEqual((body["max_tokens"], body.get("stream", False)), (0, False))
            self.assertNotIn("fallbacks", body)
            now += 200
            self.assertIsNone(await agent.prewarm())   # still fresh
            agent.history.add_words("hello")
            _ = [event async for event in agent.reply()]
            now += 200
            self.assertIsNone(await agent.prewarm())   # the call has used the cache since
            self.assertEqual(len(self.requests), 3)
            now += 60
            self.assertIsNotNone(await agent.prewarm())

    async def test_the_key(self):
        llm = self.llm()
        self.assertTrue(llm.signed_in)
        self.assertNotIn("test-key", repr(llm) + repr(vars(llm)["_client"]))
        self.assertFalse(vars(llm)["_client"].is_closed())
        await llm.close()
        self.assertTrue(vars(llm)["_client"].is_closed())


if __name__ == "__main__":
    unittest.main()
