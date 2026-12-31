"""Results of all calls so far, for the live page (design, section 17).

These are demo calls, not a representative sample: no weight, no margin of error, and the page
says so. The project's published statistics leave them out (`analysis.build_records`).
"""
from __future__ import annotations

from collections import Counter
from statistics import median
from typing import Any

from ..corpus import redact_text
from ..engine import CODE_NUMBER, CODE_VERBATIM
from ..models import (
    CODE_DONTKNOW,
    CODE_REFUSED,
    CODE_SKIPPED,
    CODE_UNCLEAR,
    Consent,
    Disposition,
    Turn,
)
from ..questionnaire import Questionnaire
from ..storage import Store
from .interview import CHANNEL, STRATUM, WORDS_SHOWN

RECENT_WORDS = 6
_NOT_COUNTED = (None, CODE_UNCLEAR, CODE_SKIPPED, CODE_DONTKNOW, CODE_REFUSED)


def results_so_far(store: Store, questionnaire: Questionnaire, *,
                   public_words: bool) -> dict[str, Any]:
    """{"calls": n, "steps": {step_id: {"n", "counts" | "median" | "recent" and "waiting"}}}

    `n` leaves out "don't know" and "prefer not to answer". Erased calls are never counted: the
    engine marks their consent as withdrawn. An open answer is only quoted once the owner of the
    line has read it: no mask finds every name, and a caller may speak of someone else. `waiting`
    says how many are left to read.
    """
    interviews = {iv.id: iv for iv in store.interviews()
                  if iv.questionnaire_id == questionnaire.id
                  and iv.channel == CHANNEL and iv.stratum == STRATUM
                  and iv.consent_survey == Consent.GRANTED.value}
    last: dict[tuple[str, str], Turn] = {}
    for turn in store.all_turns():
        if turn.interview_id in interviews and turn.code is not None:
            last[turn.interview_id, turn.step_id] = turn

    steps: dict[str, dict[str, Any]] = {}
    for step in questionnaire.steps:
        turns = [t for (_, step_id), t in last.items()
                 if step_id == step.id and t.code not in _NOT_COUNTED]
        entry: dict[str, Any] = {"n": len(turns)}
        if step.type == "numeric":
            values = [t.value_num for t in turns
                      if t.code == CODE_NUMBER and t.value_num is not None]
            entry["median"] = median(values) if values else None
        elif step.type == "open_short":
            said = sorted((t for t in turns if t.code == CODE_VERBATIM and t.raw_text),
                          key=lambda t: t.answered_at or "", reverse=True) if public_words else []
            shown = [t for t in said if interviews[t.interview_id].meta.get(WORDS_SHOWN)]
            entry["recent"] = [redact_text(t.raw_text or "", spoken_answer=True)
                               for t in shown[:RECENT_WORDS]]
            entry["waiting"] = len(said) - len(shown)
        else:
            counts = Counter(t.code for t in turns)
            entry["counts"] = {o.code: counts.get(o.code, 0) for o in step.options}
        steps[step.id] = entry
    return {"calls": len(interviews), "steps": steps}


def words_waiting(store: Store, questionnaire: Questionnaire) -> list[dict[str, str]]:
    """For the owner: the open answers that nobody has read yet, oldest first, each with the
    public reference of its call."""
    open_steps = {step.id for step in questionnaire.steps if step.type == "open_short"}
    waiting: list[dict[str, str]] = []
    for interview in store.interviews():
        if (interview.questionnaire_id != questionnaire.id or interview.channel != CHANNEL
                or interview.stratum != STRATUM or interview.meta.get(WORDS_SHOWN)
                or interview.consent_survey != Consent.GRANTED.value
                or interview.disposition == Disposition.IN_PROGRESS.value):
            continue
        waiting += [{"call": interview.meta.get("reference", ""), "step_id": turn.step_id,
                     "at": turn.answered_at or "", "words": turn.raw_text}
                    for turn in store.turns(interview.id)
                    if turn.step_id in open_steps and turn.code == CODE_VERBATIM and turn.raw_text]
    return sorted(waiting, key=lambda words: words["at"])
