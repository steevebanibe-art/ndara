"""The seven tools of the model, and what the app does with each call (design, section 10).

A tool never takes text to store: the model points to words the caller has said, and the desk
checks them. The model does not speak the questions either. A successful call returns what the app
says next, so most caller turns need a single request.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from ..questionnaire import Questionnaire, Step
from .config import VoiceSettings
from .evidence import may_answer, quote_matches, spoken_numbers, without_quote
from .interview import InterviewDesk
from .script import (
    HEARD_ENOUGH,
    SHARE_BACK_STEP,
    after,
    closing,
    notice,
    phrase,
    question_item,
    so_far,
)
from .speech import clean_text
from .types import (
    AnswerView,
    DeskReply,
    Heard,
    Lang,
    Phase,
    Proposal,
    SpokenItem,
    ToConfirm,
    ToolCall,
    ToolOutcome,
)

MAX_SAY_WORDS = 12

NOT_AN_ANSWER = ("dont_know", "refused")
"""Values of `answer` that every question accepts. They cannot be option codes."""

# --------------------------------------------------------------------------
# Definitions
# --------------------------------------------------------------------------
# Same tools, same order, same bytes on every request, or the prompt cache is lost.

_HEARD = {
    "type": "string",
    "description": "The caller's exact words that support this call, copied from what they said, "
                   "as short as possible.",
}
_SAY = {
    "type": "string",
    "description": "Optional. A short acknowledgement the app speaks before what comes next: 12 "
                   "words at most, no question, no number other than the answer. Leave it out "
                   "unless the moment calls for one; the app then uses its own.",
}
_STEP = {"type": "string", "description": "Id of the question, from the questionnaire."}
_ANSWER = {
    "type": "string",
    "description": "An option code; a number in digits; dont_know; refused; or, for an open "
                   "question, words (the app keeps the caller's own words).",
}


def _tool(name: str, description: str, properties: dict[str, Any],
          required: tuple[str, ...]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "eager_input_streaming": True,
        "input_schema": {"type": "object", "properties": properties, "required": list(required),
                         "additionalProperties": False},
    }


TOOLS: tuple[dict[str, Any], ...] = (
    _tool("record_consent",
          "The caller answered the consent question. Use it only for a clear yes or a clear no in "
          "their own words. If they asked something first, answer it instead. On success the app "
          "speaks the first question, or says goodbye.",
          {"decision": {"type": "string", "enum": ["yes", "no"]}, "heard": _HEARD, "say": _SAY},
          ("decision", "heard")),
    _tool("record_answer",
          "The caller answered the open question. On success the app speaks the next question.",
          {"step_id": _STEP, "answer": _ANSWER, "heard": _HEARD, "say": _SAY},
          ("step_id", "answer", "heard")),
    _tool("correct_answer",
          "The caller changed an answer given earlier, to another question or during the final "
          "review. On success the app speaks the question to ask now.",
          {"step_id": _STEP, "answer": _ANSWER, "heard": _HEARD, "say": _SAY},
          ("step_id", "answer", "heard")),
    _tool("repeat_question",
          "The caller did not hear or understand the open question (full), or wants to know what "
          "they can answer (choices). The app speaks it.",
          {"form": {"type": "string", "enum": ["full", "choices"]}}, ("form",)),
    _tool("explain_question",
          "The caller asks why a question is asked, or what it is for. The app speaks the approved "
          "reason, then the open question.",
          {"step_id": _STEP}, ("step_id",)),
    _tool("switch_language",
          "The caller asks for the other language, or clearly speaks it. The app goes on in that "
          "language.",
          {"language": {"type": "string", "enum": ["en", "fr"]}}, ("language",)),
    _tool("end_interview",
          "The caller wants to end the call (stop), or wants their answers deleted (erase). The "
          "app says goodbye.",
          {"reason": {"type": "string", "enum": ["stop", "erase"]}, "heard": _HEARD},
          ("reason", "heard")),
)

_SCHEMAS = {tool["name"]: tool["input_schema"] for tool in TOOLS}


# --------------------------------------------------------------------------
# Reading a call
# --------------------------------------------------------------------------

_NUMBER = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


def _number(answer: str) -> float | None:
    text = answer.replace("$", "").replace(" ", "")
    return float(text.replace(",", "")) if _NUMBER.fullmatch(text) else None


def _option(step: Step, answer: str) -> str | None:
    """The option code as the questionnaire writes it, whatever the case of the answer."""
    return next((o.code for o in step.options if o.code.lower() == answer.lower()), None)


def _accepted(step: Step) -> str:
    """What `answer` may hold for this question, in words."""
    if step.type == "numeric":
        values = "a number in digits"
    elif step.type == "open_short":
        values = "words"
    else:
        values = ", ".join(o.code for o in step.options)
    return f"{values}, {NOT_AN_ANSWER[0]} or {NOT_AN_ANSWER[1]}"


def check_input(call: ToolCall, questionnaire: Questionnaire) -> str | None:
    """None when the input can be used, otherwise one sentence for the model.

    The tools are streamed without server-side validation, so the schema is checked here.
    """
    schema = _SCHEMAS.get(call.name)
    if schema is None:
        return f"There is no tool named {call.name}. Use one of: {', '.join(_SCHEMAS)}."
    if not isinstance(call.input, dict):
        return "The input must be an object with named fields."
    fields = schema["properties"]
    for name in call.input:
        if name not in fields:
            return f"{call.name} has no field named {name}. Its fields are: {', '.join(fields)}."
    for name, rule in fields.items():
        value = call.input.get(name)
        if name not in schema["required"]:
            continue                                   # `say` is checked when it is spoken
        if not isinstance(value, str) or not value.strip():
            return f"The field {name} is missing: it must be a text."
        if "enum" in rule and value.strip() not in rule["enum"]:
            return f"The field {name} must be one of: {', '.join(rule['enum'])}."

    if "step_id" not in fields:
        return None
    step = questionnaire.step(call.input["step_id"].strip())
    if step is None:
        known = ", ".join(s.id for s in questionnaire.steps)
        return f"The field step_id must be one of: {known}."
    if "answer" not in fields:
        return None
    answer = call.input["answer"].strip().lower()
    if answer in NOT_AN_ANSWER or step.type == "open_short":
        return None
    known_value = (_number(answer) is not None if step.type == "numeric"
                   else _option(step, answer) is not None)
    return None if known_value else f"For {step.id}, the field answer must be {_accepted(step)}."


def to_proposal(call: ToolCall, questionnaire: Questionnaire) -> Proposal:
    """The answer proposed by a call that passed `check_input`."""
    step = questionnaire.step(call.input["step_id"].strip())
    if step is None:
        raise ValueError("unknown step: check_input must come first")
    answer, quote = call.input["answer"].strip().lower(), call.input["heard"].strip()
    if answer in NOT_AN_ANSWER:
        return Proposal(step.id, "dont_know" if answer == "dont_know" else "refused", quote=quote)
    if step.type == "numeric":
        return Proposal(step.id, "number", number=_number(answer), quote=quote)
    if step.type == "open_short":
        return Proposal(step.id, "words", quote=quote)
    return Proposal(step.id, "option", option=_option(step, answer), quote=quote)


_ONE = re.compile(r"\b(?:one|une?)\b", re.IGNORECASE)


def safe_say(say: str | None, recorded: AnswerView | None, lang: Lang) -> str:
    """The acknowledgement written by the model, or "" when it cannot be spoken as it is.

    It must be short, ask nothing, and hold no number other than the one just recorded: the caller
    would believe that number was taken. A bare "one" is not counted as a number, because it is a
    pronoun far more often ("a hard one").
    """
    if not isinstance(say, str):
        return ""
    text = clean_text(say)
    if not re.search(r"\w", text) or "?" in text or len(text.split()) > MAX_SAY_WORDS:
        return ""
    allowed = {recorded.number} if recorded and recorded.number is not None else set()
    if spoken_numbers(_ONE.sub(" ", text), lang).values - allowed:
        return ""
    return text if text[-1] in ".!…" else text.rstrip(",;:- ") + "."


# --------------------------------------------------------------------------
# Running a call
# --------------------------------------------------------------------------

_HINTS = {
    "not_current": "To change an earlier answer, use correct_answer.",
    "not_answered": "For the open question, use record_answer.",
    "no_consent": "Ask for their agreement first.",
}


def answer_note(reply: DeskReply, *, wrap_up: bool, how: str = "") -> str:
    """What was recorded and what the app said next, for the model. `how`: " by keypad"."""
    if reply.recorded is None:
        return _then(reply, wrap_up=wrap_up)
    return (f"Recorded{how}: {reply.recorded.step_id} = {_value(reply.recorded)}. "
            f"{_then(reply, wrap_up=wrap_up)}")


def _value(view: AnswerView) -> str:
    """An answer for the model. Its words are not repeated: they are already in the history."""
    if view.kind == "number":
        return f"{view.number:g}"
    return {"words": "the caller's words", "option": view.code}.get(view.kind, view.kind)


def _then(reply: DeskReply, *, wrap_up: bool) -> str:
    """What the app said after a success, for the model."""
    if reply.question is not None:
        return (f"The app then asked {reply.question.step_id}"
                f"{' again' if reply.same_question else ''}.")
    if wrap_up:
        return ("Every question has its answer. The app then asked whether they want to change "
                "one.")
    return "The app then said goodbye."


class ToolRunner:
    """Turns a tool call into a decision of the desk and into what the app says."""

    def __init__(self, desk: InterviewDesk, questionnaire: Questionnaire,
                 settings: VoiceSettings) -> None:
        self._desk = desk
        self._q = questionnaire
        self.wrap_up = settings.wrap_up
        """Whether a final review follows the last answer. The session turns it off when the time
        is short."""

    async def run(self, call: ToolCall, heard: Heard, *, phase: Phase,
                  already_spoke: bool) -> ToolOutcome:
        """`already_spoke`: the model said something in the same reply, before the call."""
        problem = check_input(call, self._q)
        if problem:
            return ToolOutcome(problem, is_error=True, needs_model=True, window=heard)
        handlers: dict[str, Callable[[ToolCall, Heard, Phase], Awaitable[ToolOutcome]]] = {
            "record_consent": self._consent,
            "record_answer": self._answer,
            "correct_answer": self._correct,
            "repeat_question": self._repeat,
            "explain_question": self._explain,
            "switch_language": self._switch,
            "end_interview": self._end,
        }
        outcome = await handlers[call.name](call, heard, phase)
        if already_spoke:
            outcome = replace(outcome, speech=tuple(s for s in outcome.speech if s.kind != "ack"))
        return outcome

    # -- the seven tools --

    async def _consent(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        agreed = call.input["decision"].strip() == "yes"
        reply = await self._desk.record_consent(agreed, heard, quote=call.input["heard"])
        lang = self._desk.language
        if reply.reason == "not_announced":
            return ToolOutcome("The caller had not heard the whole consent text. The app started "
                               "it again.", speech=self._desk.opening(), window=heard, reply=reply)
        if reply.reason == "consent_unclear":
            return ToolOutcome("Not recorded: those words are not a clear answer. The app asked "
                               "for a yes or a no.",
                               speech=(notice("consent_again", lang),), window=heard, reply=reply)
        if not reply.ok:
            return self._refused(reply, heard, phase)
        if not agreed:
            return ToolOutcome("The caller declined. The app said goodbye.",
                               speech=(closing(reply.closing_text),), reply=reply, close="refused")
        say = safe_say(call.input.get("say"), None, lang)
        return ToolOutcome(f"The caller agreed to take part. {_then(reply, wrap_up=self.wrap_up)}",
                           speech=after(reply, lead=say, lang=lang, wrap_up=self.wrap_up),
                           reply=reply)

    async def _answer(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        proposal = to_proposal(call, self._q)
        reply = await self._desk.answer(proposal, heard)
        lang = self._desk.language
        if reply.reason == "question_not_heard" and reply.question:
            return ToolOutcome("Not recorded: the caller had heard less than half of the question. "
                               "The app finished it.",
                               speech=(notice("let_me_finish", lang),
                                       question_item(reply.question, form="full", lang=lang)),
                               window=heard, reply=reply)
        if reply.reason == "not_named":
            return self._read_back(ToConfirm(proposal), reply, heard, phase)
        if not reply.ok or reply.recorded is None:
            return self._refused(reply, heard, phase)
        return self._answered(reply, safe_say(call.input.get("say"), reply.recorded, lang))

    def _answered(self, reply: DeskReply, say: str = "") -> ToolOutcome:
        """`say`: the acknowledgement of the model, when it can be spoken."""
        return ToolOutcome(
            answer_note(reply, wrap_up=self.wrap_up),
            speech=after(reply, lead=say, lang=self._desk.language, wrap_up=self.wrap_up),
            reply=reply, close=None if reply.question or self.wrap_up else "completed")

    async def _correct(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        proposal = to_proposal(call, self._q)
        reply = await self._desk.correct(proposal, heard)
        lang = self._desk.language
        if reply.reason == "not_named":
            return self._read_back(ToConfirm(proposal, correction=True), reply, heard, phase)
        if reply.reason == "unchanged":
            return ToolOutcome("Nothing changed: that answer was already recorded. The app said "
                               "so.", window=heard, reply=reply,
                               speech=(notice("already_noted", lang),
                                       *self.still_open(reply, heard)))
        if not reply.ok or reply.recorded is None or reply.previous is None:
            return self._refused(reply, heard, phase)
        return self._corrected(reply, heard, call.input["heard"],
                               safe_say(call.input.get("say"), reply.recorded, lang))

    def _corrected(self, reply: DeskReply, heard: Heard, quote: str,
                   say: str = "") -> ToolOutcome:
        assert reply.recorded is not None and reply.previous is not None
        lang = self._desk.language
        parts = [f"Changed {reply.recorded.step_id} from {_value(reply.previous)} to "
                 f"{_value(reply.recorded)}."]
        if reply.dropped:
            parts.append(f"No longer applies: {', '.join(reply.dropped)}.")
        if reply.reopened:
            parts.append(f"Must now be asked: {', '.join(reply.reopened)}.")

        # "Five, sorry. And at the supermarket." The second sentence may answer the open question.
        rest = without_quote(heard, quote, lang) if reply.same_question else None
        step = self._q.step(reply.question.step_id) if reply.question else None
        if rest and step and may_answer(step, rest, lang):
            parts.append(f"{step.id} is still open, and the caller may have just answered it. If "
                         "so, record it now. The app has not repeated the question.")
            lead = after(reply, lead=say, lang=lang)[:1]
            return ToolOutcome(" ".join(parts), needs_model=True, speech=lead, window=rest,
                               reply=reply)
        parts.append(_then(reply, wrap_up=self.wrap_up))
        return ToolOutcome(
            " ".join(parts), window=rest, reply=reply,
            speech=after(reply, lead=say, lang=lang, question_fraction=heard.question_fraction,
                         wrap_up=self.wrap_up),
            close=None if reply.question or self.wrap_up else "completed")

    def _read_back(self, value: ToConfirm, reply: DeskReply, heard: Heard,
                   phase: Phase) -> ToolOutcome:
        """The model understood a choice that the caller did not name. The app asks them whether
        it is right, in the same words for every choice (section 9)."""
        step, lang = self._q.step(value.proposal.step_id), self._desk.language
        option = step.option_by_code(value.proposal.option or "") if step else None
        again = replace(heard, probes=heard.probes + 1)
        if step is None or option is None:
            return self._refused(reply, heard, phase)
        if step.type == "yes_no":
            # "So I'll note: no. Is that right?" "No." Nobody can tell what that means.
            if value.correction or reply.question is None:
                return self._refused(reply, heard, phase)
            return ToolOutcome(
                f"Not recorded: the caller did not say yes or no. The app asked {step.id} again "
                "with its choices.", window=again, reply=reply,
                speech=(question_item(reply.question, form="choices", lang=lang),))
        return ToolOutcome(
            f"Not recorded yet: the caller did not name {option.code}. The app asked them whether "
            "it is right, and records it by itself after a plain yes.", window=again, reply=reply,
            speech=(notice("say_back", lang, label=option.label_for(lang)),),
            asks=True, to_confirm=value)

    async def confirm(self, value: ToConfirm, heard: Heard) -> ToolOutcome | None:
        """The caller has just said yes to the value that the app read back. None when it still
        cannot be recorded: then the model decides."""
        proposal = value.proposal
        if value.correction:
            reply = await self._desk.correct(proposal, heard, path="rules")
            if reply.ok and reply.recorded and reply.previous:
                return self._corrected(reply, heard, proposal.quote)
            return None
        reply = await self._desk.answer(proposal, heard, path="rules")
        return self._answered(reply) if reply.ok and reply.recorded else None

    async def _repeat(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        choices = call.input["form"].strip() == "choices"
        lang, question = self._desk.language, await self._desk.question()
        again = replace(heard, probes=heard.probes + 1)
        if question is not None:
            item = question_item(question, form="choices" if choices else "full", lang=lang)
            what = f"{question.step_id} again{' with its choices' if choices else ''}"
            return ToolOutcome(f"The app asked {what}.", speech=(item,), window=again)
        if phase in ("opening", "consent"):
            item = notice("consent_how", lang) if choices else self._desk.consent_item()
            return ToolOutcome("The app asked for their agreement again.", speech=(item,),
                               window=again)
        return ToolOutcome("The app asked again whether they want to change an answer.",
                           speech=(notice("anything_to_change", lang),), window=again)

    async def _explain(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        lang, step_id = self._desk.language, call.input["step_id"].strip()
        why = SpokenItem("why", self._desk.why(step_id) or phrase("why_generic", lang),
                         step_id=step_id)
        question = await self._desk.question()
        if question is not None:
            then = question_item(question, form="short", lang=lang)
        elif phase in ("opening", "consent"):
            then = notice("consent_again", lang)
        else:
            then = notice("anything_else", lang)
        return ToolOutcome(f"The app gave the approved reason for {step_id}, then asked again what "
                           "was open.", speech=(why, then),
                           window=replace(heard, probes=heard.probes + 1))

    async def _switch(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        language: Lang = "fr" if call.input["language"].strip() == "fr" else "en"
        if language == self._desk.language:
            return ToolOutcome(f"The call is already in {language}.", is_error=True,
                               needs_model=True, window=heard)
        reply = await self._desk.set_language(language)
        if not reply.ok:
            return self._refused(reply, heard, phase)
        return ToolOutcome(f"The call goes on in {language}. The app asked again what was open, in "
                           "that language.", speech=self.in_new_language(reply, phase),
                           reply=reply, language=language)

    async def _end(self, call: ToolCall, heard: Heard, phase: Phase) -> ToolOutcome:
        lang = self._desk.language
        if not quote_matches(call.input["heard"], heard.text(), lang):
            return ToolOutcome("The call goes on: the words in heard are not in what the caller "
                               "said. Copy them exactly, or ask what they want.",
                               is_error=True, needs_model=True, window=heard)
        if call.input["reason"].strip() == "erase":
            return await self.erase()
        return await self.stop(heard, phase)

    # -- also used by the session, for the same requests understood without the model --

    async def erase(self) -> ToolOutcome:
        reply = await self._desk.erase()
        return ToolOutcome("The answers were deleted. The app said goodbye.", reply=reply,
                           speech=(closing(phrase("erased", self._desk.language)),),
                           close="erased")

    async def stop(self, heard: Heard, phase: Phase) -> ToolOutcome:
        """The caller wants to end the call. Before consent it is a refusal; during the final
        review, a normal end."""
        lang = self._desk.language
        if phase in ("opening", "consent"):
            reply = await self._desk.record_consent(False, heard, path="rules")
            return ToolOutcome("The caller declined. The app said goodbye.", reply=reply,
                               speech=(closing(reply.closing_text),), close="refused")
        if phase == "wrap_up":
            return await self.complete()
        reply = await self._desk.close("stopped")
        return ToolOutcome("The interview stopped. The app said goodbye.", reply=reply,
                           speech=(closing(phrase("goodbye_stopped", lang)),), close="stopped")

    async def complete(self) -> ToolOutcome:
        """Nothing left to ask or to change."""
        reply = await self._desk.close("completed")
        others = so_far(await self._desk.counts(SHARE_BACK_STEP), self._desk.language)
        goodbye = f"{others} {reply.closing_text}" if others else reply.closing_text
        return ToolOutcome("The interview is complete. The app said goodbye.", reply=reply,
                           speech=(closing(goodbye),), close="completed")

    def in_new_language(self, reply: DeskReply, phase: Phase) -> tuple[SpokenItem, ...]:
        """What to say once the language has changed. Before consent, the whole opening: it must
        be heard in the language of the agreement."""
        lang = self._desk.language
        if phase in ("opening", "consent"):
            return self._desk.opening()
        then = (question_item(reply.question, form="full", lang=lang) if reply.question
                else notice("anything_to_change", lang))
        return notice("language_switched", lang), then

    def still_open(self, reply: DeskReply, heard: Heard) -> tuple[SpokenItem, ...]:
        """The open question again, or the end of the final review."""
        lang = self._desk.language
        if reply.question is None:
            return (notice("anything_else", lang),)
        short = heard.question_fraction >= HEARD_ENOUGH
        return (question_item(reply.question, form="short" if short else "full", lang=lang),)

    def _refused(self, reply: DeskReply, heard: Heard, phase: Phase) -> ToolOutcome:
        """The engine or the evidence checks said no: the model decides what to say."""
        detail = reply.detail or f"Refused: {reply.reason}."
        if phase == "wrap_up" and reply.reason in ("closed", "not_current"):
            detail = "Every question already has its answer. To change one, use correct_answer."
        elif reply.reason in _HINTS:
            detail = f"{detail} {_HINTS[reply.reason]}"
        return ToolOutcome(f"Nothing was recorded. {detail}", is_error=True, needs_model=True,
                           window=heard, reply=reply)
