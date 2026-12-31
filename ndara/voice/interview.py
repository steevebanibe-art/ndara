"""The interview desk: the only code of the voice package that writes survey data.

Everything goes through `InterviewEngine`, which keeps the order of the questions, the skip rules,
the codes and the bounds. The desk adds the evidence checks of section 9 in front of it, and
publishes an event once the write is done, never before.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

from ..corpus import redact_text
from ..engine import CODE_NUMBER, CODE_VERBATIM, AnswerRejected, InterviewEngine, Prompt
from ..models import (
    CODE_DONTKNOW,
    CODE_REFUSED,
    Consent,
    Disposition,
    Interview,
    Turn,
)
from ..questionnaire import Step
from ..storage import Store
from . import evidence
from .script import phrase
from .types import (
    AnswerPath,
    AnswerView,
    CallInfo,
    CloseReason,
    DeskReply,
    Emit,
    Heard,
    Lang,
    OpenQuestion,
    Proposal,
    SpokenItem,
    Utterance,
)

STRATUM = "inbound"
CHANNEL = "phone"
WORDS_SHOWN = "words_shown"
"""Mark on an interview: the owner of the line has read its open answers, and lets the page quote
them in the results."""

_SAY_BACK = {"number_not_heard", "alternatives", "conflict", "not_named"}
"""Refusals that end when the caller confirms the value that the interviewer says back."""

_NOT_ANSWERED = {
    "dont_know": {"en": "doesn't know", "fr": "ne sait pas"},
    "refused": {"en": "prefers not to answer", "fr": "préfère ne pas répondre"},
}

T = TypeVar("T")


@dataclass(frozen=True)
class _Waiting:
    """A value that the next words of the caller may confirm: one that was refused, or one that
    the interviewer has put in a question."""

    heard: tuple[Utterance, ...]         # what the caller had said by then
    refused: Proposal | None = None
    asked: str = ""

    def holds(self, step: Step, proposal: Proposal, lang: Lang) -> bool:
        if self.refused is None:
            return evidence.said_back(step, proposal, self.asked, lang)
        return self.refused == replace(proposal, quote=self.refused.quote)

    def since(self, heard: Heard) -> tuple[Utterance, ...]:
        """The words of the caller since then."""
        known = len(self.heard)
        if heard.utterances[:known] == self.heard:
            return heard.utterances[known:]
        return tuple(u for u in heard.utterances if u not in self.heard)


def answer_view(step: Step, turn: Turn, lang: Lang) -> AnswerView:
    """A stored turn, for people."""
    code = turn.code or ""
    common = {"step_id": step.id, "code": code, "unit": step.unit, "method": turn.method,
              "flags": tuple(turn.flags)}
    if code == CODE_DONTKNOW:
        return AnswerView(kind="dont_know", number=None, label=_NOT_ANSWERED["dont_know"][lang],
                          **common)
    if code == CODE_REFUSED:
        return AnswerView(kind="refused", number=None, label=_NOT_ANSWERED["refused"][lang],
                          **common)
    if code == CODE_NUMBER:
        value = turn.value_num if turn.value_num is not None else 0.0
        return AnswerView(kind="number", number=value, label=f"{value:g}", **common)
    if code == CODE_VERBATIM:
        return AnswerView(kind="words", number=None, label=turn.raw_text or "", **common)
    option = step.option_by_code(code)
    return AnswerView(kind="option", number=None,
                      label=option.label_for(lang) if option else code, **common)


class InterviewDesk:
    """One desk per call. The async methods take the desk's lock and run the engine in a thread,
    because the engine writes to SQLite. A refusal comes back as DeskReply(ok=False), never as an
    exception."""

    interview_id: str | None
    language: Lang

    def __init__(self, engine: InterviewEngine, call: CallInfo, *, emit: Emit,
                 public_words: bool = True) -> None:
        self.interview_id = None
        self.language = call.language
        self._engine = engine
        self._call = call
        self._emit = emit
        self._public_words = public_words
        self._lock = asyncio.Lock()
        self._refused: _Waiting | None = None
        self._asked: _Waiting | None = None

    # ---------- start and consent ----------

    async def start(self) -> None:
        def work() -> str | None:
            return self._engine.start(
                language=self.language, stratum=STRATUM, channel=CHANNEL,
                respondent_hash=self._call.caller_hash, trial=self._call.demo,
                reference=self._call.call_ref).interview_id

        self.interview_id = await self._run(work)

    def opening(self) -> tuple[SpokenItem, ...]:
        """The three cycles of section 13. The caller cannot cut them: a consent given in the
        middle of a sentence is not a consent."""
        q, lang = self._engine.q, self.language
        items = [SpokenItem("announcement", q.prompt("announce", lang), interruptible=False)]
        other: Lang = "fr" if lang == "en" else "en"
        if other in q.languages:
            items.append(SpokenItem("announcement", phrase("other_language_hint", other),
                                    interruptible=False, language=other))
        items.append(self.consent_item())
        return tuple(items)

    def consent_item(self) -> SpokenItem:
        return SpokenItem("consent", self._engine.q.prompt("consent_survey", self.language),
                          interruptible=False, preemptible=True)

    async def announcement_heard(self) -> None:
        await self._run(lambda: self._engine.mark_announced(self._id()))

    async def record_consent(self, agreed: bool, heard: Heard, *, quote: str = "",
                             method: str = "voice", path: AnswerPath = "llm") -> DeskReply:
        """A yes or a no to the survey. Words read by the model are checked first."""
        last = heard.last()

        def work() -> DeskReply:
            if path == "llm":
                verdict = evidence.check_consent(agreed, quote, heard, self.language)
                if not verdict.ok:
                    raise AnswerRejected(verdict.reason, verdict.detail)
            prompt = self._engine.record_consent(
                self._id(), granted=agreed, method=method,
                raw_text=last.text if last and method == "voice" else "")
            return self._reply(prompt)

        reply = await self._try(work)
        if reply.ok:
            self._emit("call.consent", {"granted": agreed, "method": method})
        return reply

    # ---------- questions and answers ----------

    async def question(self) -> OpenQuestion | None:
        """The open question, or None before consent and after the last answer."""
        return await self._run(self._open)

    async def answer(self, proposal: Proposal, heard: Heard, *, method: str = "voice",
                     path: AnswerPath = "llm") -> DeskReply:
        """Record the answer to the open question. The checks of section 9 apply to words only;
        keys are their own evidence."""
        voice = method == "voice"

        def work() -> DeskReply:
            step = self._engine.q.step(proposal.step_id)
            flags: tuple[str, ...] = ()
            open_now = self._engine.current(self._id())
            # For any other step the engine refuses below, and its reason is the useful one.
            if voice and step is not None and open_now.step_id == step.id:
                flags = self._checked(step, proposal, heard, correction=False)
            code, number = _engine_value(proposal)
            words = heard.text() if voice else ""
            if voice and proposal.kind == "words":
                # Not the side remarks made before the answer.
                words = evidence.quoted_words(heard, proposal.quote, self.language, whole=True)
            prompt = self._engine.submit_coded(
                self._id(), step_id=proposal.step_id, code=code, value_num=number,
                raw_text=words, method=method,
                confidence=None if voice else 1.0, asked_at=heard.asked_at,
                duration_ms=heard.duration_ms() if voice else None, probes=heard.probes,
                flags=flags)
            return self._reply(prompt, recorded=self._view(proposal.step_id))

        reply = await self._try(work, proposal=proposal, heard=heard)
        if reply.ok and reply.recorded:
            self._emit("answer.recorded", self._answer_data(reply.recorded, path))
        elif not reply.ok:
            self._emit("answer.rejected", {"step_id": proposal.step_id, "reason": reply.reason})
        return reply

    async def keypad(self, digits: str, heard: Heard) -> DeskReply:
        """An option key, or a number typed on the keypad."""
        question = await self.question()
        if question is None:
            return DeskReply(False, "not_current", "No question is open.")
        if question.type == "open_short" or not digits.isdigit():
            return DeskReply(False, "need_text", question=question, same_question=True)
        if question.type == "numeric":
            proposal = Proposal(question.step_id, "number", number=float(digits))
        else:
            code = next((o["code"] for o in question.options if o["dtmf"] == digits), None)
            if code is None:
                return DeskReply(False, "unknown_code", question=question, same_question=True)
            proposal = Proposal(question.step_id, "option", option=code)
        return await self.answer(proposal, heard, method="dtmf", path="keypad")

    def said_back(self, question: str, heard: Heard) -> None:
        """The interviewer has just asked this. When it holds a value ("So five people, counting
        you?") and the caller agrees, that value can be recorded at the first proposal."""
        self._asked = _Waiting(heard.utterances, asked=question)

    async def correct(self, proposal: Proposal, heard: Heard, *,
                      path: AnswerPath = "llm") -> DeskReply:
        """Change an earlier answer. The engine then repairs the skip pattern."""
        def work() -> DeskReply:
            before = self._open()
            step = self._engine.q.step(proposal.step_id)
            flags: tuple[str, ...] = ()
            if step is not None:
                flags = self._checked(step, proposal, heard, correction=True)
            code, number = _engine_value(proposal)
            done = self._engine.correct(
                self._id(), step_id=proposal.step_id, code=code, value_num=number,
                raw_text=evidence.quoted_words(heard, proposal.quote, self.language),
                method="voice", flags=flags)
            now = self._question(done.prompt)
            return self._reply(
                done.prompt, recorded=self._view(proposal.step_id),
                previous=answer_view(step, done.old, self.language) if step else None,
                reopened=done.reopened, dropped=done.dropped,
                same_question=bool(before and now and before.step_id == now.step_id))

        reply = await self._try(work, proposal=proposal, heard=heard)
        if reply.ok and reply.recorded and reply.previous:
            self._emit("answer.corrected", {
                **self._answer_data(reply.recorded, path),
                "old_label": self._shown(reply.previous), "new_label": self._shown(reply.recorded),
                "reopened": list(reply.reopened), "dropped": list(reply.dropped)})
        elif not reply.ok:
            self._emit("answer.rejected", {"step_id": proposal.step_id, "reason": reply.reason})
        return reply

    async def unclear(self, heard: Heard, *, cause: str) -> DeskReply:
        """One failed turn on the open question. `cause`: silence, bad_key, not_understood or
        model_down. After the last allowed one, the engine moves on."""
        words = heard.text() if cause in ("not_understood", "model_down") else ""
        before = await self.question()
        if before is None:
            return DeskReply(False, "not_current", "No question is open.")

        def work() -> DeskReply:
            prompt = self._engine.submit_unclear(
                self._id(), step_id=before.step_id, raw_text=words,
                method="dtmf" if cause == "bad_key" else "voice", asked_at=heard.asked_at,
                duration_ms=heard.duration_ms() if words else None, flags=(cause,))
            now = self._question(prompt)
            return self._reply(prompt,
                               same_question=now is not None and now.step_id == before.step_id)

        reply = await self._try(work)
        if reply.ok:
            self._emit("answer.rejected", {"step_id": before.step_id, "reason": cause,
                                           "gave_up": not reply.same_question})
        return reply

    # ---------- the rest of the call ----------

    async def set_language(self, language: Lang) -> DeskReply:
        def work() -> DeskReply:
            before = self._open()
            prompt = self._engine.set_language(self._id(), language)
            self.language = language
            return self._reply(prompt, same_question=before is not None)

        return await self._try(work)

    async def close(self, reason: CloseReason) -> DeskReply:
        """End early. No effect on an interview that is already over."""
        if self.interview_id is None:
            return DeskReply(True, finished=True)
        return await self._run(
            lambda: self._reply(self._engine.close(self._id(), reason=reason)))

    async def erase(self) -> DeskReply:
        """Delete everything the caller said, then take the call off the live page."""
        if self.interview_id is not None:
            reply = await self._run(lambda: self._reply(self._engine.erase(self._id())))
        else:
            reply = DeskReply(True, finished=True)
        self._emit("call.erased", {})
        return reply

    async def answers(self) -> tuple[AnswerView, ...]:
        """The answers recorded so far, in the order of the questionnaire."""
        def work() -> tuple[AnswerView, ...]:
            turns = self._engine.answers(self._id())
            return tuple(answer_view(step, turns[step.id], self.language)
                         for step in self._engine.q.steps if step.id in turns)

        return await self._run(work) if self.interview_id else ()

    async def disposition(self) -> str:
        def work() -> str:
            interview = self._engine.store.get_interview(self._id())
            return interview.disposition if interview else Disposition.UNKNOWN_ELIGIBLE.value

        return await self._run(work) if self.interview_id else Disposition.BREAKOFF.value

    async def counts(self, step_id: str) -> dict[str, int]:
        """How the calls so far answered a choice question, this one included. Empty if it
        cannot be read: the goodbye must not depend on it."""
        def work() -> dict[str, int]:
            from .results import results_so_far      # results.py imports this module
            try:
                steps = results_so_far(self._engine.store, self._engine.q,
                                       public_words=False)["steps"]
                return dict(steps.get(step_id, {}).get("counts", {}))
            except Exception:                        # noqa: BLE001
                return {}

        return await self._run(work)

    def why(self, step_id: str) -> str | None:
        return self._engine.why(step_id, self.language)

    # ---------- inside the thread ----------

    def _id(self) -> str:
        if self.interview_id is None:
            raise AnswerRejected("closed", "The interview has not started.")
        return self.interview_id

    def _open(self) -> OpenQuestion | None:
        return self._question(self._engine.current(self._id())) if self.interview_id else None

    def _question(self, prompt: Prompt) -> OpenQuestion | None:
        if prompt.kind != "question":
            return None
        steps, lang = self._engine.q.steps, self.language
        position = next(n for n, s in enumerate(steps, start=1) if s.id == prompt.step_id)
        step = steps[position - 1]
        text = step.prompt(lang)
        return OpenQuestion(
            step_id=step.id, type=step.type, text=text, short_text=step.prompt_court(lang) or text,
            options=tuple({"code": o.code, "dtmf": o.dtmf, "label": o.label_for(lang)}
                          for o in step.options),
            unit=step.unit, minimum=step.min, maximum=step.max, position=position,
            total=len(steps))

    def _reply(self, prompt: Prompt, **more: Any) -> DeskReply:
        """An accepted request, with what must be asked now. `more`: other DeskReply fields."""
        return DeskReply(ok=True, question=self._question(prompt), finished=prompt.done,
                         closing_text=prompt.text if prompt.done else "", **more)

    def _view(self, step_id: str) -> AnswerView | None:
        step, turn = self._engine.q.step(step_id), self._engine.answers(self._id()).get(step_id)
        return answer_view(step, turn, self.language) if step and turn else None

    def _checked(self, step: Step, proposal: Proposal, heard: Heard, *,
                 correction: bool) -> tuple[str, ...]:
        """The flags of an accepted proposal. AnswerRejected when the words do not support it."""
        confirmed = any(
            waiting.holds(step, proposal, self.language)
            and evidence.confirms(step, proposal, waiting.since(heard), self.language)
            for waiting in (self._refused, self._asked) if waiting is not None)
        verdict = evidence.check_proposal(step, proposal, heard, self.language,
                                          correction=correction, confirmed=confirmed)
        if not verdict.ok:
            raise AnswerRejected(verdict.reason, verdict.detail)
        return verdict.flags

    # ---------- outside the thread ----------

    async def _run(self, work: Callable[[], T]) -> T:
        async with self._lock:
            return await asyncio.to_thread(work)

    async def _try(self, work: Callable[[], DeskReply], *, proposal: Proposal | None = None,
                   heard: Heard | None = None) -> DeskReply:
        """Run, and turn a refusal of the engine or of the evidence checks into a reply."""
        def guarded() -> DeskReply:
            try:
                reply = work()
            except AnswerRejected as refusal:
                if proposal and heard and refusal.reason in _SAY_BACK:
                    self._refused = _Waiting(heard.utterances, refused=proposal)
                return DeskReply(False, refusal.reason, refusal.detail, question=self._open(),
                                 same_question=True)
            if proposal or not reply.same_question:
                self._refused = self._asked = None
            return reply

        return await self._run(guarded)

    def _shown(self, view: AnswerView) -> str:
        """The label for the public page: no words at all when they are private."""
        if view.kind != "words":
            return view.label
        return redact_text(view.label, spoken_answer=True) if self._public_words else ""

    def _answer_data(self, view: AnswerView, path: AnswerPath) -> dict[str, object]:
        return {"step_id": view.step_id, "kind": view.kind, "code": view.code,
                "number": view.number, "label": self._shown(view), "unit": view.unit,
                "method": view.method, "path": path, "flags": list(view.flags)}


def _engine_value(proposal: Proposal) -> tuple[str | None, float | None]:
    """A proposal in the words of the engine: code, number."""
    return {
        "option": lambda: (proposal.option or "", None),
        "number": lambda: (None, proposal.number),
        "words": lambda: (CODE_VERBATIM, None),
        "dont_know": lambda: (CODE_DONTKNOW, None),
        "refused": lambda: (CODE_REFUSED, None),
    }[proposal.kind]()


def close_orphans(store: Store, engine: InterviewEngine) -> int:
    """Close the interviews that an earlier process left open: every call ends with a final
    disposition, even when the server was killed."""
    open_calls = [iv for iv in store.interviews(Disposition.IN_PROGRESS.value)
                  if iv.channel == CHANNEL and iv.stratum == STRATUM]
    for interview in open_calls:
        engine.close(interview.id, reason="restart")
    return len(open_calls)


# --------------------------------------------------------------------------
# For the owner of the line, once a call is over
# --------------------------------------------------------------------------

def erase_call(store: Store, engine: InterviewEngine, call_ref: str) -> bool:
    """Delete what was said in the call that has this public reference, as if the caller had asked
    for it. False when no such call is known."""
    interview = _find(store, call_ref)
    if interview is None:
        return False
    if interview.consent_survey != Consent.WITHDRAWN.value:    # erased already
        engine.erase(interview.id)
    return True


def show_words(store: Store, call_ref: str) -> bool:
    """The owner has read the open answers of this call: they may be quoted in the results. False
    when no such call is known, or when nothing of it may be shown."""
    interview = _find(store, call_ref)
    if interview is None or interview.consent_survey != Consent.GRANTED.value:
        return False
    interview.meta[WORDS_SHOWN] = True
    store.save_interview(interview)
    return True


def _find(store: Store, call_ref: str) -> Interview | None:
    return next((iv for iv in store.interviews() if call_ref
                 and iv.channel == CHANNEL and iv.stratum == STRATUM
                 and iv.meta.get("reference") == call_ref), None)
