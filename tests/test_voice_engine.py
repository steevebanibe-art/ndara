"""The engine and the questionnaire of the live voice line (docs/voice_design.md, sections 7, 8).

Standard library only: no network, no key, no environment variable. The coder of these tests
raises when it is called, because an answer of the voice line is already coded.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ndara.analysis import build_records  # noqa: E402
from ndara.audit import audit_interview, item_report  # noqa: E402
from ndara.coding import RulesCoder  # noqa: E402
from ndara.corpus import CorpusWriter, redact_text  # noqa: E402
from ndara.engine import AnswerRejected, InterviewEngine  # noqa: E402
from ndara.models import (  # noqa: E402
    CODE_DONTKNOW,
    CODE_REFUSED,
    CODE_SKIPPED,
    CODE_UNCLEAR,
    Interview,
    Turn,
)
from ndara.questionnaire import Questionnaire  # noqa: E402
from ndara.storage import Store  # noqa: E402

QUESTIONNAIRES = ROOT / "data" / "questionnaires"
FOOD_PULSE = QUESTIONNAIRES / "voice" / "food_pulse.json"

NUMBER, WORDS = "__num__", "__verbatim__"

ANSWERS = {
    "household_size": {"value_num": 4, "raw_text": "There are four of us."},
    "main_shop": {"code": "supermarket", "raw_text": "The supermarket, mostly."},
    "food_spend_week": {"value_num": 120, "raw_text": "About a hundred and twenty."},
    "price_change": {"code": "more", "raw_text": "Way more."},
    "ate_less": {"code": "yes", "raw_text": "Yes, my mother did."},
    "cut_first": {"code": "meat_fish", "raw_text": "Meat."},
    "veg_days": {"value_num": 3, "raw_text": "Three."},
    "hardest_food": {"code": WORDS, "raw_text": "Eggs, by far."},
}


class NoCoder:
    def code_answer(self, step, text, lang):
        raise AssertionError("the voice line must not call the coder")


class EngineCase(unittest.TestCase):
    offer_corpus = False

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.store = Store(self.folder / "voice.db")
        self.addCleanup(self.store.close)
        self.q = Questionnaire.load(FOOD_PULSE)
        self.engine = self.new_engine(self.q)

    def new_engine(self, questionnaire, *, coder=None, offer_corpus=None):
        return InterviewEngine(
            self.store, questionnaire, coder or NoCoder(),
            CorpusWriter(self.store, self.folder / "corpus"),
            offer_corpus=self.offer_corpus if offer_corpus is None else offer_corpus)

    # -- building an interview --

    def start(self, language="en", **more):
        more = {"respondent_hash": "r_caller", "stratum": "inbound", "channel": "phone", **more}
        return self.engine.start(language=language, **more).interview_id

    def agreed(self, language="en", **more):
        """An interview where the caller has heard the announcement and agreed."""
        iid = self.start(language, **more)
        self.engine.mark_announced(iid)
        self.engine.record_consent(iid, granted=True, method="voice", raw_text="Yes.")
        return iid

    def answer(self, iid, step_id, **value):
        return self.engine.submit_coded(iid, step_id=step_id, **(value or ANSWERS[step_id]))

    def answered(self, iid, *, until=None, **changes):
        """Answers the open questions, in order, up to `until` (not answered)."""
        while (prompt := self.engine.current(iid)).kind == "question" and prompt.step_id != until:
            self.answer(iid, prompt.step_id, **changes.get(prompt.step_id, {}))
        return prompt

    # -- reading what is stored --

    def interview(self, iid) -> Interview:
        return self.store.get_interview(iid)

    def turns(self, iid, step_id=None) -> list[Turn]:
        return [t for t in self.store.turns(iid) if step_id in (None, t.step_id)]

    def rows(self):
        """Everything in the database, table by table."""
        tables = [r[0] for r in self.store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {t: [tuple(r) for r in self.store.conn.execute(f"SELECT * FROM {t}")]
                for t in tables}

    def assertRefused(self, reason, call, *args, **kwargs):
        """The engine refuses, and nothing at all is written: no turn, no change, no log line."""
        before = self.rows()
        with self.assertRaises(AnswerRejected) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.rows(), before, "a refusal must not write anything")
        return caught.exception


# --------------------------------------------------------------------------
# Start, announcement, consent
# --------------------------------------------------------------------------

class TestStart(EngineCase):
    def test_the_announcement_comes_first(self):
        prompt = self.engine.start(language="en", stratum="inbound", channel="phone")
        self.assertEqual((prompt.kind, prompt.text), ("announce", self.q.prompt("announce", "en")))

    def test_the_recording_consent_is_never_asked_on_this_line(self):
        iid = self.start()
        self.engine.mark_announced(iid)
        prompt = self.engine.record_consent(iid, granted=True, method="voice")
        self.assertEqual((prompt.kind, prompt.step_id), ("question", "household_size"))
        self.answered(iid)
        stored = self.interview(iid)
        self.assertEqual(stored.consent_corpus, "pending", "never asked is not refused")
        self.assertIs(stored.meta["corpus_offered"], False)

    def test_submit_skips_it_too(self):
        engine = self.new_engine(self.q, coder=RulesCoder())
        iid = engine.start(language="en", stratum="inbound").interview_id
        engine.submit(iid)                                       # the announcement was heard
        self.assertEqual(engine.submit(iid, text="yes").step_id, "household_size")

    def test_the_old_line_still_asks_it(self):
        self.engine = self.new_engine(self.q, offer_corpus=True)
        iid = self.start()
        self.engine.mark_announced(iid)
        prompt = self.engine.record_consent(iid, granted=True, method="voice")
        self.assertEqual(prompt.step_id, "__consent_corpus__")
        self.assertNotIn("corpus_offered", self.interview(iid).meta)
        self.assertRefused("no_consent", self.answer, iid, "household_size")

    def test_a_trial_call_stays_out_of_the_published_figures(self):
        trial, real = self.agreed(trial=True), self.agreed()
        self.answered(trial)
        self.answered(real)
        self.assertIs(self.interview(trial).meta["essai"], True)
        self.assertIn("essai", self.interview(trial).flags)
        self.assertNotIn("essai", self.interview(real).meta)
        self.assertEqual([r["id"] for r in build_records(self.store, self.q)], [real])

    def test_an_unknown_language_falls_back_to_the_first(self):
        self.assertEqual(self.interview(self.start("km")).language, "en")

    def test_an_unknown_interview_is_a_key_error(self):
        for call in (
                lambda: self.engine.mark_announced("iv_none"),
                lambda: self.engine.current("iv_none"),
                lambda: self.engine.record_consent("iv_none", granted=True, method="voice"),
                lambda: self.engine.submit_coded("iv_none", step_id="main_shop", code="market"),
                lambda: self.engine.submit_unclear("iv_none", step_id="main_shop"),
                lambda: self.engine.correct("iv_none", step_id="main_shop", code="market"),
                lambda: self.engine.set_language("iv_none", "fr"),
                lambda: self.engine.close("iv_none", reason="hangup"),
                lambda: self.engine.erase("iv_none"),
                lambda: self.engine.answers("iv_none")):
            with self.assertRaises(KeyError):
                call()


class TestAnnouncement(EngineCase):
    def test_marking_it_twice_changes_nothing(self):
        iid = self.start()
        first = self.engine.mark_announced(iid)
        before = self.rows()
        second = self.engine.mark_announced(iid)
        self.assertEqual(self.rows(), before)
        self.assertEqual(first.step_id, "__consent_survey__")
        self.assertEqual(second, first)
        self.assertEqual(self.turns(iid), [])

    def test_current_writes_nothing_at_any_moment(self):
        iid = self.start()

        def reading(expected):
            before = self.rows()
            self.assertEqual(self.engine.current(iid).step_id, expected)
            self.assertEqual(self.rows(), before)

        reading("__announce__")
        self.engine.mark_announced(iid)
        reading("__consent_survey__")
        self.engine.record_consent(iid, granted=True, method="voice")
        reading("household_size")
        # The next question does not apply after a no: `current` passes over it without a skip turn.
        self.answered(iid, until="ate_less")
        self.engine.store.save_turn(Turn(iid, "ate_less", seq=len(self.turns(iid)), code="no"))
        reading("veg_days")
        self.answered(iid)
        reading("__end__")


class TestConsent(EngineCase):
    def ready(self):
        iid = self.start()
        self.engine.mark_announced(iid)
        return iid

    def test_an_agreement(self):
        iid = self.ready()
        prompt = self.engine.record_consent(
            iid, granted=True, method="voice", raw_text="Yes, my name is Paul Smith, go ahead.")
        stored = self.interview(iid)
        self.assertEqual(prompt.step_id, "household_size")
        self.assertEqual(stored.consent_survey, "granted")
        self.assertEqual(stored.meta["consent"]["method"], "voice")
        self.assertTrue(stored.meta["consent"]["at"])
        self.assertEqual(stored.meta["consent"]["words"], "Yes, my name is [NOM], go ahead.")

    def test_the_log_holds_the_method_and_no_words(self):
        for granted, kind in ((True, "consent_survey_granted"), (False, "consent_survey_refused")):
            iid = self.ready()
            self.engine.record_consent(iid, granted=granted, method="voice", raw_text="my words")
            lines = [e for e in self.store.events_since("", [kind]) if e["interview_id"] == iid]
            self.assertEqual([e["payload"] for e in lines], [{"method": "voice"}])

    def test_agreeing_needs_the_whole_announcement(self):
        self.assertRefused("not_announced", self.engine.record_consent, self.start(),
                           granted=True, method="voice", raw_text="yes")

    def test_a_refusal_ends_the_call_at_any_moment(self):
        for iid in (self.start(), self.ready()):
            prompt = self.engine.record_consent(iid, granted=False, method="voice",
                                                raw_text="No, leave me alone.")
            stored = self.interview(iid)
            self.assertTrue(prompt.done)
            self.assertEqual(prompt.text, self.q.prompt("refusal_ack", "en"))
            self.assertEqual((stored.consent_survey, stored.disposition), ("refused", "refusal"))
            self.assertTrue(stored.ended_at)
            self.assertEqual(stored.meta["consent"]["words"], "", "the goodbye says none is kept")
            self.assertEqual(self.turns(iid), [])

    def test_nothing_can_be_recorded_after_a_refusal(self):
        iid = self.ready()
        self.engine.record_consent(iid, granted=False, method="dtmf")
        self.assertRefused("closed", self.engine.record_consent, iid, granted=True, method="voice")
        self.assertRefused("closed", self.answer, iid, "household_size")
        self.assertRefused("closed", self.engine.submit_unclear, iid, step_id="household_size")
        self.assertRefused("closed", self.engine.correct, iid, step_id="household_size",
                           value_num=4)
        self.assertRefused("closed", self.engine.set_language, iid, "fr")
        self.assertEqual(self.engine.current(iid).text, self.q.prompt("refusal_ack", "en"))

    def test_agreeing_twice(self):
        self.assertRefused("already_consented", self.engine.record_consent, self.agreed(),
                           granted=True, method="voice")

    def test_no_answer_before_the_agreement(self):
        for iid in (self.start(), self.ready()):
            self.assertRefused("no_consent", self.answer, iid, "household_size")
            self.assertRefused("no_consent", self.engine.submit_unclear, iid,
                               step_id="household_size")
            self.assertRefused("no_consent", self.engine.correct, iid, step_id="household_size",
                               value_num=4)


# --------------------------------------------------------------------------
# Answers
# --------------------------------------------------------------------------

class TestAnswers(EngineCase):
    def test_a_full_call(self):
        iid = self.agreed()
        end = self.answered(iid)
        stored = self.interview(iid)
        self.assertEqual((stored.disposition, bool(stored.ended_at)), ("complete", True))
        self.assertEqual(end.text, self.q.prompt("thanks", "en"))
        self.assertNotIn("{code}", end.text)
        self.assertEqual({t.step_id: t.value_num if t.code == NUMBER else t.code
                          for t in self.turns(iid)},
                         {"household_size": 4, "main_shop": "supermarket", "food_spend_week": 120,
                          "price_change": "more", "ate_less": "yes", "cut_first": "meat_fish",
                          "veg_days": 3, "hardest_food": WORDS})
        self.assertEqual(self.turns(iid, "hardest_food")[0].raw_text, "Eggs, by far.")

    def test_what_a_turn_keeps(self):
        iid = self.agreed()
        self.engine.submit_coded(
            iid, step_id="household_size", value_num=4, raw_text="Four of us.", method="voice",
            asked_at="2027-01-08T10:15:04+00:00", duration_ms=2300, flags=("barge_in", "barge_in"))
        self.engine.submit_coded(iid, step_id="main_shop", code="market", method="dtmf",
                                 confidence=1.0)
        said, typed = self.turns(iid)
        self.assertEqual((said.code, said.value_num, said.raw_text, said.method, said.confidence),
                         (NUMBER, 4.0, "Four of us.", "voice", None))
        self.assertEqual((said.asked_at, said.duration_ms, said.relances, said.flags),
                         ("2027-01-08T10:15:04+00:00", 2300, 0, ["barge_in"]))
        self.assertTrue(said.answered_at)
        self.assertEqual((typed.code, typed.value_num, typed.raw_text, typed.method,
                          typed.confidence), ("market", None, "", "dtmf", 1.0))

    def test_the_longest_skip_path_is_still_a_complete_interview(self):
        iid = self.agreed()
        self.answered(iid, ate_less={"code": "no"})
        self.assertEqual(self.interview(iid).disposition, "complete")
        [skip] = self.turns(iid, "cut_first")
        self.assertEqual((skip.code, skip.method), (CODE_SKIPPED, "filter"))

    def test_the_wrong_question(self):
        iid = self.agreed()
        self.assertRefused("unknown_step", self.answer, iid, "favourite_colour", code="blue")
        refusal = self.assertRefused("not_current", self.answer, iid, "main_shop")
        self.assertIn("household_size", refusal.detail)
        self.answer(iid, "household_size")
        self.assertRefused("not_current", self.answer, iid, "household_size", value_num=5)

    def test_a_question_that_does_not_apply(self):
        iid = self.agreed()
        self.answered(iid, until="veg_days", ate_less={"code": "no"})
        self.assertRefused("not_current", self.answer, iid, "cut_first")

    def test_after_the_last_question(self):
        iid = self.agreed()
        self.answered(iid)
        self.assertRefused("closed", self.answer, iid, "hardest_food")

    def test_numbers_that_are_not_numbers(self):
        iid = self.agreed()
        for value in (None, float("nan"), float("inf"), True, "4"):
            with self.subTest(value=value):
                self.assertRefused("need_number", self.answer, iid, "household_size",
                                   value_num=value)
        self.assertRefused("need_number", self.answer, iid, "household_size", code="supermarket")
        self.assertRefused("need_number", self.answer, iid, "household_size", code=WORDS,
                           raw_text="four")

    def test_bounds(self):
        for value in (0, 21, -4, 0.5, 1e9):
            iid = self.agreed()
            with self.subTest(value=value):
                refusal = self.assertRefused("out_of_range", self.answer, iid, "household_size",
                                             value_num=value)
                self.assertIn("from 1 to 20", refusal.detail)
        for value in (1, 20):
            iid = self.agreed()
            self.answer(iid, "household_size", value_num=value)
            self.assertEqual(self.turns(iid)[0].value_num, value)

    def test_an_unlikely_number_is_kept_and_flagged(self):
        for step_id, value, flags in (("household_size", 12, []),
                                      ("household_size", 15, ["hors_plage_plausible"]),
                                      ("food_spend_week", 10, []),
                                      ("food_spend_week", 0, ["hors_plage_plausible"]),
                                      ("food_spend_week", 1500, ["hors_plage_plausible"])):
            with self.subTest(step_id=step_id, value=value):
                iid = self.agreed()
                self.answered(iid, until=step_id)
                self.answer(iid, step_id, value_num=value)
                self.assertEqual(self.turns(iid, step_id)[0].flags, flags)

    def test_unknown_codes(self):
        iid = self.agreed()
        self.answer(iid, "household_size")
        for code in (None, "", "lidl", "Supermarket", NUMBER, WORDS, CODE_UNCLEAR, CODE_SKIPPED):
            with self.subTest(code=code):
                refusal = self.assertRefused("unknown_code", self.answer, iid, "main_shop",
                                             code=code, raw_text="At Lidl.")
                self.assertIn("supermarket, market, small_shop, other", refusal.detail)

    def test_an_open_question_takes_words_only(self):
        iid = self.agreed()
        self.answered(iid, until="hardest_food")
        self.assertRefused("unknown_code", self.answer, iid, "hardest_food", raw_text="Eggs")
        self.assertRefused("unknown_code", self.answer, iid, "hardest_food", code="eggs",
                           raw_text="Eggs")
        for nothing in ("", "   "):
            self.assertRefused("need_text", self.answer, iid, "hardest_food", code=WORDS,
                               raw_text=nothing)

    def test_every_question_takes_dont_know_and_a_refusal(self):
        for code in (CODE_DONTKNOW, CODE_REFUSED):
            iid = self.agreed()
            for step in self.q.steps:
                if self.engine.current(iid).step_id == step.id:
                    self.answer(iid, step.id, code=code, value_num=4, raw_text="I'd rather not.")
            self.assertEqual({(t.code, t.value_num) for t in self.turns(iid)
                              if t.code != CODE_SKIPPED}, {(code, None)})
            self.assertEqual(self.interview(iid).disposition, "complete")
            record, = [r for r in build_records(self.store, self.q) if r["id"] == iid]
            self.assertEqual(set(record), {"id", "stratum", "language"}, "not a value")

    def test_names_and_phone_numbers_are_removed_before_storage(self):
        for said, kept in (
                ("c'est le riz", "c'est le riz"),
                ("Je m'appelle Awa Diallo, et c'est la viande.",
                 "Je m'appelle [NOM], et c'est la viande."),
                ("Je m’appelle Awa Diallo, c’est le riz.", "Je m’appelle [NOM], c’est le riz."),
                ("le riz, rappelez-moi au 6 99 12 34 56", "le riz, rappelez-moi au [TEL]")):
            with self.subTest(said=said):
                iid = self.agreed("fr")
                self.answered(iid, until="hardest_food")
                self.answer(iid, "hardest_food", code=WORDS, raw_text=said)
                self.assertEqual(self.turns(iid, "hardest_food")[0].raw_text, kept)

    def test_the_old_line_keeps_its_own_redaction(self):
        self.assertEqual(redact_text("c'est le riz"), "c'est [NOM]")
        self.assertEqual(redact_text("c'est le riz", spoken_answer=True), "c'est le riz")
        self.assertEqual(redact_text("My name is Paul", spoken_answer=True), "My name is [NOM]")

    def test_who_and_where_the_caller_is(self):
        """What a live call may show or store: the ways people say these things on the phone."""
        for said, kept in (
                ("I'm John Smith from Oakland.", "I'm [NOM] from Oakland."),
                ("This is John Smith speaking.", "This is [NOM] speaking."),
                ("John Smith speaking.", "[NOM] speaking."),
                ("Call me Mary Jane Watson.", "Call me [NOM]."),
                ("My name's Ada, and beef.", "My name's [NOM], and beef."),
                ("Je suis Jean Dupont.", "Je suis [NOM]."),
                ("Jean Dupont à l'appareil.", "[NOM] à l'appareil."),
                ("I live at 1420 Maple Street, apartment 5.", "I live at [ADRESSE], apartment 5."),
                ("fourteen twenty Maple Road", "[ADRESSE]"),
                ("J'habite 12 rue de la Paix.", "J'habite [ADRESSE]."),
                ("Write to john dot smith at gmail dot com", "Write [EMAIL]"),
                ("(415) 555-2671", "[TEL]"),
                ("four one five, five five five, two six seven one", "[TEL]")):
            with self.subTest(said):
                self.assertEqual(redact_text(said, spoken_answer=True), kept)

    def test_answers_that_look_like_it(self):
        for said in ("I'm hungry.", "I'm Mexican, so tortillas.", "Je suis végétarien.",
                     "It's the Safeway on Main Street.", "20 dollars on street food",
                     "I am at the store by 5 most days.", "between 100 and 150, maybe 200",
                     "Beef, it went from 4 to 7 dollars a pound.", "This is crazy.",
                     "Call me later.", "Le poisson, 12 euros le kilo", "one or two, three at most"):
            with self.subTest(said):
                self.assertEqual(redact_text(said, spoken_answer=True), said)

    def test_long_words_do_not_hold_the_server(self):
        """The masks run on the loop that also carries the other calls."""
        for piece in ("a.", "A", "A-", "A ", "1 ", "one ", "a at ", "12 a ", "12 rue de ", "I'm A ",
                      "@a."):
            with self.subTest(piece):
                began = time.perf_counter()
                redact_text(piece * (4000 // len(piece)), spoken_answer=True)
                self.assertLess(time.perf_counter() - began, 0.5)


class TestUnclear(EngineCase):
    def test_the_question_comes_back_twice_then_the_interview_moves_on(self):
        iid = self.agreed()
        step = self.q.step("household_size")
        first = self.engine.submit_unclear(iid, step_id=step.id, raw_text="mumble",
                                           flags=("not_understood",))
        second = self.engine.submit_unclear(iid, step_id=step.id, flags=("silence",))
        third = self.engine.submit_unclear(iid, step_id=step.id, flags=("silence",))
        self.assertEqual((first.step_id, first.text), (step.id, step.prompt_court("en")))
        self.assertEqual((second.step_id, second.text), (step.id, step.prompt("en")))
        self.assertEqual(second.note, self.q.prompt("relance_dtmf", "en"))
        self.assertEqual(third.step_id, "main_shop")
        self.assertEqual([(t.code, t.relances, t.flags) for t in self.turns(iid)], [
            (CODE_UNCLEAR, 1, ["not_understood", "relance"]),
            (CODE_UNCLEAR, 2, ["silence", "relance"]),
            (CODE_UNCLEAR, 2, ["silence"])])
        self.assertEqual(self.engine.answers(iid), {}, "a non-response is not an answer")

    def test_an_answer_after_two_failures_remembers_them(self):
        iid = self.agreed()
        self.engine.submit_unclear(iid, step_id="household_size")
        self.engine.submit_unclear(iid, step_id="household_size")
        self.engine.submit_coded(iid, step_id="household_size", value_num=4, probes=1)
        self.assertEqual(self.turns(iid)[-1].relances, 3, "two failures and one clarification")
        self.assertEqual(self.engine.current(iid).step_id, "main_shop")

    def test_it_is_about_the_open_question_only(self):
        self.assertRefused("not_current", self.engine.submit_unclear, self.agreed(),
                           step_id="main_shop")

    def test_a_question_given_up_does_not_count_as_answered(self):
        iid = self.agreed()
        while (prompt := self.engine.current(iid)).kind == "question":
            self.engine.submit_unclear(iid, step_id=prompt.step_id)
        self.assertEqual(self.interview(iid).disposition, "breakoff")


# --------------------------------------------------------------------------
# Corrections
# --------------------------------------------------------------------------

class TestCorrection(EngineCase):
    def test_the_old_answer_stays_as_a_trace_only(self):
        iid = self.agreed()
        self.answer(iid, "household_size")
        done = self.engine.correct(iid, step_id="household_size", value_num=5,
                                   raw_text="Five, sorry.", flags=("approximate",))
        old, new = self.turns(iid, "household_size")
        self.assertEqual((old.code, old.value_num), (None, None))
        self.assertEqual(old.raw_text, "There are four of us.")
        self.assertEqual(old.flags, ["superseded", "was:4"])
        self.assertEqual((new.code, new.value_num, new.raw_text), (NUMBER, 5.0, "Five, sorry."))
        self.assertEqual(new.flags, ["approximate", "correction"])
        self.assertGreater(new.seq, old.seq)
        self.assertEqual((done.old.value_num, done.new.value_num), (4.0, 5.0))
        self.assertEqual((done.reopened, done.dropped, done.prompt.step_id),
                         ((), (), "main_shop"))

    def test_only_the_new_value_is_counted(self):
        iid = self.agreed()
        self.answer(iid, "household_size")
        self.engine.correct(iid, step_id="household_size", value_num=5)
        self.engine.correct(iid, step_id="household_size", value_num=6)
        self.answered(iid)
        self.assertEqual(self.engine.answers(iid)["household_size"].value_num, 6)
        self.assertEqual(build_records(self.store, self.q)[0]["household_size"], 6)
        [item] = [i for i in item_report(self.q, self.turns(iid))
                  if i["step_id"] == "household_size"]
        self.assertEqual(item["n"], 1)
        self.assertEqual(self.interview(iid).disposition, "complete")

    def test_the_trace_names_every_kind_of_answer(self):
        iid = self.agreed()
        self.answered(iid)
        for step_id, value, was in (("main_shop", {"code": "market"}, "supermarket"),
                                    ("main_shop", {"code": CODE_REFUSED}, "market"),
                                    ("main_shop", {"code": "other"}, CODE_REFUSED),
                                    ("food_spend_week", {"value_num": 90.5}, "120"),
                                    ("food_spend_week", {"code": CODE_DONTKNOW}, "90.5"),
                                    ("hardest_food", {"code": WORDS, "raw_text": "Beef."}, WORDS)):
            with self.subTest(step_id=step_id, was=was):
                self.engine.correct(iid, step_id=step_id, **value)
                self.assertIn(f"was:{was}", self.turns(iid, step_id)[-2].flags)

    def test_what_cannot_be_corrected(self):
        iid = self.agreed()
        self.answered(iid, until="veg_days", ate_less={"code": "no"})
        correct = self.engine.correct
        self.assertRefused("not_answered", correct, iid, step_id="veg_days", value_num=3)
        self.assertRefused("not_answered", correct, iid, step_id="hardest_food", code=WORDS,
                           raw_text="Eggs")
        self.assertRefused("not_answered", correct, iid, step_id="cut_first", code="staples")
        self.engine.submit_unclear(iid, step_id="veg_days")
        self.assertRefused("not_answered", correct, iid, step_id="veg_days", value_num=3)
        self.assertRefused("unknown_step", correct, iid, step_id="nothing", code="market")

    def test_a_correction_that_changes_nothing(self):
        iid = self.agreed()
        self.answered(iid)
        correct = self.engine.correct
        self.assertRefused("unchanged", correct, iid, step_id="household_size", value_num=4)
        self.assertRefused("unchanged", correct, iid, step_id="main_shop", code="supermarket")
        self.assertRefused("unchanged", correct, iid, step_id="hardest_food", code=WORDS,
                           raw_text="Eggs, by far.")
        self.assertEqual(correct(iid, step_id="hardest_food", code=WORDS,
                                 raw_text="Beef.").new.raw_text, "Beef.")

    def test_the_new_value_passes_the_same_checks(self):
        iid = self.agreed()
        self.answered(iid)
        correct = self.engine.correct
        self.assertRefused("out_of_range", correct, iid, step_id="household_size", value_num=40)
        self.assertRefused("need_number", correct, iid, step_id="household_size", code="four")
        self.assertRefused("unknown_code", correct, iid, step_id="main_shop", code="lidl")
        self.assertRefused("need_text", correct, iid, step_id="hardest_food", code=WORDS)

    def test_a_correction_that_reopens_a_question(self):
        iid = self.agreed()
        self.answered(iid, until="hardest_food", ate_less={"code": "no"})
        done = self.engine.correct(iid, step_id="ate_less", code="yes")
        self.assertEqual((done.reopened, done.dropped, done.prompt.step_id),
                         (("cut_first",), (), "cut_first"))
        self.assertEqual(self.turns(iid, "cut_first")[0].flags, ["superseded", "was:__skipped__"])
        # Questions already answered are passed over on the way back.
        self.assertEqual(self.answer(iid, "cut_first").step_id, "hardest_food")
        self.assertTrue(self.answer(iid, "hardest_food").done)
        record = build_records(self.store, self.q)[0]
        self.assertEqual((record["ate_less"], record["cut_first"]), ("yes", "meat_fish"))

    def test_a_correction_that_drops_an_answer(self):
        iid = self.agreed()
        self.answered(iid, until="hardest_food")
        done = self.engine.correct(iid, step_id="ate_less", code="no")
        self.assertEqual((done.reopened, done.dropped, done.prompt.step_id),
                         ((), ("cut_first",), "hardest_food"))
        old, skip = self.turns(iid, "cut_first")
        self.assertEqual((old.code, old.flags), (None, ["superseded", "was:meat_fish"]))
        self.assertEqual((skip.code, skip.method), (CODE_SKIPPED, "filter"))
        self.answered(iid)
        self.assertNotIn("cut_first", build_records(self.store, self.q)[0])
        self.assertEqual(self.interview(iid).disposition, "complete")

    def test_reopened_then_dropped(self):
        """Scenario 6 of the design, on the same call."""
        iid = self.agreed()
        self.answered(iid, until="veg_days", ate_less={"code": "no"})
        self.assertEqual(self.engine.correct(iid, step_id="ate_less", code="yes").reopened,
                         ("cut_first",))
        self.answer(iid, "cut_first", code="fruit_veg")
        done = self.engine.correct(iid, step_id="ate_less", code="no")
        self.assertEqual((done.dropped, done.prompt.step_id), (("cut_first",), "veg_days"))
        self.assertNotIn("cut_first", self.engine.answers(iid))

    def test_a_filter_changed_while_its_question_is_open(self):
        iid = self.agreed()
        self.answered(iid, until="cut_first")
        done = self.engine.correct(iid, step_id="ate_less", code="no")
        self.assertEqual((done.dropped, done.prompt.step_id), ((), "veg_days"),
                         "there was no answer to drop")
        self.assertEqual([t.code for t in self.turns(iid, "cut_first")], [CODE_SKIPPED])

    def test_a_filter_changed_twice_before_its_question_is_asked(self):
        iid = self.agreed()
        self.answered(iid, until="veg_days", ate_less={"code": "no"})
        self.engine.correct(iid, step_id="ate_less", code="yes")
        done = self.engine.correct(iid, step_id="ate_less", code="no")
        self.assertEqual((done.reopened, done.dropped, done.prompt.step_id), ((), (), "veg_days"))
        self.assertEqual([t.code for t in self.turns(iid, "cut_first")], [None, CODE_SKIPPED],
                         "a question that does not apply always has a skip turn")

    def test_a_question_that_had_failed_once_is_asked_again(self):
        """The failed turn of `cut_first` must not pass for an answer."""
        iid = self.agreed()
        self.answered(iid, until="cut_first")
        self.engine.submit_unclear(iid, step_id="cut_first")
        self.engine.correct(iid, step_id="ate_less", code="no")
        done = self.engine.correct(iid, step_id="ate_less", code="yes")
        self.assertEqual((done.reopened, done.prompt.step_id), (("cut_first",), "cut_first"))

    def test_a_question_given_up_can_be_answered_after_all(self):
        iid = self.agreed()
        for _ in range(3):
            self.engine.submit_unclear(iid, step_id="household_size")
        done = self.engine.correct(iid, step_id="household_size", value_num=4)
        self.assertEqual((done.old.code, done.prompt.step_id), (CODE_UNCLEAR, "main_shop"))
        self.assertEqual(self.engine.answers(iid)["household_size"].value_num, 4)

    def test_after_the_last_question(self):
        iid = self.agreed()
        self.answered(iid)
        ended = self.interview(iid).ended_at
        done = self.engine.correct(iid, step_id="veg_days", value_num=5)
        self.assertTrue(done.prompt.done)
        self.assertEqual((self.interview(iid).disposition, self.interview(iid).ended_at),
                         ("complete", ended))

    def test_a_finished_interview_goes_back_to_work_for_a_reopened_question(self):
        iid = self.agreed()
        self.answered(iid, ate_less={"code": "no"})
        done = self.engine.correct(iid, step_id="ate_less", code="yes")
        self.assertEqual(done.prompt.step_id, "cut_first")
        self.assertEqual((self.interview(iid).disposition, self.interview(iid).ended_at),
                         ("in_progress", None))
        self.assertTrue(self.answer(iid, "cut_first").done)
        self.assertEqual(self.interview(iid).disposition, "complete")
        self.assertTrue(self.interview(iid).ended_at)

    def test_a_chain_of_questions(self):
        """Three questions, each asked because of the one before."""
        raw = json.loads(FOOD_PULSE.read_text(encoding="utf-8"))

        def yes_no(step_id, after=None):
            text = {"en": f"{step_id}?", "fr": f"{step_id} ?"}
            condition = {"ask_if": {"step": after, "equals": "yes"}} if after else {}
            return {"id": step_id, "type": "yes_no", "text": text, **condition}

        raw["steps"] = [yes_no("a"), yes_no("b", "a"), yes_no("c", "b"), yes_no("d")]
        self.engine = self.new_engine(Questionnaire.from_dict(raw))
        iid = self.agreed()
        for step_id in "abc":
            self.answer(iid, step_id, code="yes")

        dropped = self.engine.correct(iid, step_id="a", code="no")
        self.assertEqual((dropped.dropped, dropped.prompt.step_id), (("b", "c"), "d"))
        self.assertEqual(set(self.engine.answers(iid)), {"a"})

        reopened = self.engine.correct(iid, step_id="a", code="yes")
        self.assertEqual(reopened.prompt.step_id, "b")
        self.assertIn("b", reopened.reopened)
        self.assertEqual(self.answer(iid, "b", code="yes").step_id, "c")
        self.assertEqual(self.answer(iid, "c", code="no").step_id, "d")
        self.assertTrue(self.answer(iid, "d", code="yes").done)
        self.assertEqual({s: t.code for s, t in self.engine.answers(iid).items()},
                         {"a": "yes", "b": "yes", "c": "no", "d": "yes"})

    def test_the_log_names_the_question_and_nothing_else(self):
        iid = self.agreed()
        self.answer(iid, "household_size")
        self.engine.correct(iid, step_id="household_size", value_num=5, raw_text="Five, sorry.")
        [line] = self.store.events_since("", ["answer_corrected"])
        self.assertEqual(line["payload"],
                         {"step": "household_size", "reopened": [], "dropped": []})


# --------------------------------------------------------------------------
# Language, end, deletion
# --------------------------------------------------------------------------

class TestLanguage(EngineCase):
    def test_before_the_agreement_everything_must_be_heard_again(self):
        iid = self.start()
        self.engine.mark_announced(iid)
        prompt = self.engine.set_language(iid, "fr")
        self.assertEqual((prompt.kind, prompt.text), ("announce", self.q.prompt("announce", "fr")))
        self.assertRefused("not_announced", self.engine.record_consent, iid, granted=True,
                           method="voice")
        self.engine.mark_announced(iid)
        self.assertEqual(self.engine.record_consent(iid, granted=True, method="voice").text,
                         self.q.step("household_size").prompt("fr"))

    def test_during_the_questions(self):
        iid = self.agreed()
        self.answer(iid, "household_size")
        prompt = self.engine.set_language(iid, "fr")
        self.assertEqual(prompt.text, self.q.step("main_shop").prompt("fr"))
        self.engine.set_language(iid, "en")
        self.assertEqual(self.interview(iid).meta["languages"], ["en", "fr", "en"])
        self.assertEqual(self.interview(iid).consent_survey, "granted")

    def test_the_same_language_changes_nothing(self):
        iid = self.start()
        self.engine.mark_announced(iid)
        before = self.rows()
        self.assertEqual(self.engine.set_language(iid, "en").step_id, "__consent_survey__")
        self.assertEqual(self.rows(), before)

    def test_a_language_the_questionnaire_does_not_have(self):
        refusal = self.assertRefused("unknown_language", self.engine.set_language, self.agreed(),
                                     "km")
        self.assertIn("en, fr", refusal.detail)


class TestClose(EngineCase):
    def test_before_the_agreement(self):
        iid = self.start()
        self.engine.close(iid, reason="hangup")
        stored = self.interview(iid)
        self.assertEqual((stored.disposition, stored.meta["close_reason"]), ("breakoff", "hangup"))
        self.assertTrue(stored.ended_at)

    def test_the_share_of_answers_decides_after_it(self):
        for until, expected in (("household_size", "breakoff"), ("price_change", "breakoff"),
                                ("ate_less", "partial"), ("veg_days", "partial"),
                                ("hardest_food", "complete")):
            with self.subTest(until=until):
                iid = self.agreed()
                self.answered(iid, until=until)
                self.assertTrue(self.engine.close(iid, reason="stopped").done)
                self.assertEqual(self.interview(iid).disposition, expected)

    def test_closing_again_changes_nothing(self):
        iid = self.agreed()
        self.answered(iid)
        before = self.rows()
        self.assertTrue(self.engine.close(iid, reason="hangup").done)
        self.assertEqual(self.rows(), before)

    def test_nothing_is_recorded_after_the_end(self):
        iid = self.agreed()
        self.answered(iid, until="price_change")
        self.engine.close(iid, reason="silence")
        self.assertRefused("closed", self.answer, iid, "price_change")
        self.assertRefused("closed", self.engine.correct, iid, step_id="household_size",
                           value_num=5)


class TestErase(EngineCase):
    PRIVATE = ("There are four", "supermarket, mostly", "my mother", "Eggs, by far", "r_caller",
               "Yes, go on", "Five, sorry", "was:")

    def stored_text(self):
        return json.dumps(self.rows(), ensure_ascii=False, default=str)

    def test_nothing_is_left_of_what_was_said(self):
        iid = self.start()
        self.engine.mark_announced(iid)
        self.engine.record_consent(iid, granted=True, method="voice", raw_text="Yes, go on")
        self.answer(iid, "household_size")
        self.engine.correct(iid, step_id="household_size", value_num=5, raw_text="Five, sorry")
        self.answered(iid)
        for words in self.PRIVATE:
            self.assertIn(words, self.stored_text())
        turns = len(self.turns(iid))

        prompt = self.engine.erase(iid)
        self.assertTrue(prompt.done)
        for words in self.PRIVATE:
            self.assertNotIn(words, self.stored_text())
        self.assertEqual(len(self.turns(iid)), turns, "the rows stay, empty")
        for turn in self.turns(iid):
            self.assertEqual((turn.raw_text, turn.code, turn.value_num, turn.confidence,
                              turn.audio_path, turn.flags),
                             (None, None, None, None, None, ["erased"]))
        stored = self.interview(iid)
        self.assertEqual((stored.consent_survey, stored.disposition, stored.respondent_hash),
                         ("withdrawn", "refusal", ""))
        self.assertEqual(stored.meta["close_reason"], "erased")
        self.assertEqual(self.engine.answers(iid), {})
        self.assertEqual(build_records(self.store, self.q), [])

    def test_at_any_moment(self):
        before_consent = self.start()
        during = self.agreed()
        self.answered(during, until="price_change")
        refused = self.start()
        self.engine.record_consent(refused, granted=False, method="voice")
        for iid in (before_consent, during, refused):
            self.engine.erase(iid)
            self.assertEqual(self.interview(iid).disposition, "refusal")
            self.assertTrue(self.interview(iid).ended_at)
            self.assertRefused("closed", self.answer, iid, "price_change")
            self.assertRefused("closed", self.engine.record_consent, iid, granted=True,
                               method="voice")

    def test_the_recordings_go_too_and_nobody_elses(self):
        """On a line that keeps recordings: the caller's files go, the others stay, now and when
        the withdrawal code of the erased interview is used later."""
        self.engine = self.new_engine(self.q, coder=RulesCoder(), offer_corpus=True)
        paths, codes = {}, {}
        for caller in ("r_first", "r_second"):
            iid = self.engine.start(language="en", stratum="inbound",
                                    respondent_hash=caller).interview_id
            self.engine.submit(iid)
            self.engine.submit(iid, text="yes")
            self.engine.submit(iid, text="yes")
            self.engine.submit(iid, text="4", audio_bytes=b"voice")
            paths[iid] = Path(self.turns(iid)[0].audio_path)
            self.engine.close(iid, reason="stopped")
            codes[iid] = self.interview(iid).withdrawal_code
        first, second = paths
        self.engine.erase(first)
        self.assertFalse(paths[first].exists())
        self.assertIsNone(self.interview(first).withdrawal_code)
        self.engine.withdraw(codes[first])
        self.assertTrue(paths[second].exists(), "somebody else's recording was deleted")
        self.assertEqual([i["interview_id"] for i in self.store.corpus_items()], [second])

    def test_a_withdrawal_without_a_person_deletes_nothing(self):
        self.engine = self.new_engine(self.q, coder=RulesCoder(), offer_corpus=True)
        iid = self.start()
        self.engine.submit(iid)
        self.engine.submit(iid, text="yes")
        self.engine.submit(iid, text="yes")
        self.engine.submit(iid, text="4", audio_bytes=b"voice")
        self.assertEqual(self.engine.corpus.withdraw(""), 0)
        self.assertTrue(Path(self.turns(iid)[0].audio_path).exists())


# --------------------------------------------------------------------------
# Reads, log, quality report
# --------------------------------------------------------------------------

class TestReads(EngineCase):
    def test_the_answers_that_count(self):
        iid = self.agreed()
        self.answer(iid, "household_size", code=CODE_REFUSED)
        self.answer(iid, "main_shop", code=CODE_DONTKNOW)
        for _ in range(3):
            self.engine.submit_unclear(iid, step_id="food_spend_week")
        self.answer(iid, "price_change")
        self.answer(iid, "ate_less", code="no")
        self.engine.submit_unclear(iid, step_id="veg_days")
        self.assertEqual({s: t.code for s, t in self.engine.answers(iid).items()},
                         {"household_size": CODE_REFUSED, "main_shop": CODE_DONTKNOW,
                          "price_change": "more", "ate_less": "no"})

    def test_the_approved_reason(self):
        self.assertEqual(self.engine.why("veg_days", "en"),
                         "It shows whether the quality of meals holds, not only the quantity.")
        self.assertIsNone(self.engine.why("veg_days", "km"), "never in another language")
        self.assertIsNone(self.engine.why("nothing", "en"))

    def test_events_since(self):
        for at, kind, n in (("2027-01-01T00:00:00+00:00", "voice_call", 1),
                            ("2027-01-02T00:00:00+00:00", "voice_call", 2),
                            ("2027-01-02T00:00:01+00:00", "other", 3),
                            ("2027-01-03T00:00:00+00:00", "voice_usage", 4)):
            self.store.conn.execute("INSERT INTO events (at, kind, interview_id, payload) "
                                    "VALUES (?,?,?,?)", (at, kind, None, json.dumps({"n": n})))
        found = self.store.events_since("2027-01-02T00:00:00+00:00",
                                        ["voice_call", "voice_usage"])
        self.assertEqual([e["payload"]["n"] for e in found], [2, 4])
        self.assertEqual(set(found[0]), {"at", "kind", "interview_id", "payload"})
        self.assertEqual(self.store.events_since("2027-01-01", []), [])


class TestQualityReport(EngineCase):
    def test_a_dropped_answer_is_not_a_missing_one(self):
        iid = self.agreed()
        self.answered(iid)
        self.engine.correct(iid, step_id="ate_less", code="no")
        report = {i["step_id"]: i for i in item_report(self.q, self.turns(iid))}
        self.assertNotIn("cut_first", report)
        self.assertEqual({i["item_nonresponse_rate"] for i in report.values()}, {0.0})

    def test_a_reopened_question_never_asked_is_not_a_missing_answer(self):
        iid = self.agreed()
        self.answered(iid, ate_less={"code": "no"})
        self.engine.correct(iid, step_id="ate_less", code="yes")
        self.engine.close(iid, reason="hangup")
        self.assertNotIn("cut_first",
                         {i["step_id"] for i in item_report(self.q, self.turns(iid))})

    def failed_checks(self, **answers):
        iid = self.agreed()
        self.answered(iid, **answers)
        return audit_interview(self.q, self.interview(iid),
                               self.turns(iid)).details["failed_checks"]

    def test_the_consistency_check(self):
        cut = {"cut_first": {"code": "fruit_veg"}}
        self.assertEqual(self.failed_checks(**cut, veg_days={"value_num": 7}), ["chk_fruit_veg"])
        self.assertEqual(self.failed_checks(**cut, veg_days={"value_num": 6}), [])
        self.assertEqual(self.failed_checks(veg_days={"value_num": 7}), [])

    def test_not_answering_is_not_a_contradiction(self):
        cut = {"cut_first": {"code": "fruit_veg"}}
        for code in (CODE_DONTKNOW, CODE_REFUSED):
            self.assertEqual(self.failed_checks(**cut, veg_days={"code": code}), [])


# --------------------------------------------------------------------------
# The questionnaire
# --------------------------------------------------------------------------

class TestFoodPulse(unittest.TestCase):
    """The rules of section 7. A mistake in this file is heard by every caller."""

    @classmethod
    def setUpClass(cls):
        cls.raw = json.loads(FOOD_PULSE.read_text(encoding="utf-8"))
        cls.q = Questionnaire.load(FOOD_PULSE)

    def spoken(self):
        """Every text that a voice may read, with its place in the file."""
        for key, block in self.raw["prompts"].items():
            for lang, text in block.items():
                yield f"prompts.{key}.{lang}", lang, text
        for step in self.raw["steps"]:
            for field in ("text", "text_court", "why"):
                for lang, text in step[field].items():
                    yield f"{step['id']}.{field}.{lang}", lang, text
            for option in step.get("options", []):
                for lang, labels in option["labels"].items():
                    yield f"{step['id']}.{option['code']}.{lang}", lang, labels[0]

    def test_the_eight_questions_in_order(self):
        self.assertEqual([(s.id, s.type) for s in self.q.steps], [
            ("household_size", "numeric"), ("main_shop", "single_choice"),
            ("food_spend_week", "numeric"), ("price_change", "single_choice"),
            ("ate_less", "yes_no"), ("cut_first", "single_choice"), ("veg_days", "numeric"),
            ("hardest_food", "open_short")])
        self.assertEqual((self.q.languages, self.q.country, self.q.currency),
                         (["en", "fr"], "US", "USD"))
        self.assertEqual(self.q.title_for("fr"), "Le coût de l'alimentation")

    def test_no_practice_turn_on_the_phone(self):
        self.assertNotIn("calibrage", self.q.prompts)

    def test_every_text_exists_in_both_languages(self):
        for block in (*self.raw["prompts"].values(),
                      *(step[f] for step in self.raw["steps"]
                        for f in ("text", "text_court", "why")),
                      *(o["labels"] for step in self.raw["steps"]
                        for o in step.get("options", []))):
            self.assertEqual(set(block), {"en", "fr"})
            self.assertTrue(all(block.values()))
        self.assertIn("yes_label", self.raw["prompts"])
        self.assertIn("no_label", self.raw["prompts"])

    def test_texts_are_written_for_the_ear(self):
        """No digits, no symbols, no key instructions: the voice reads them as they are."""
        for place, _, text in self.spoken():
            with self.subTest(place=place):
                self.assertNotRegex(text, r"\d")
                self.assertNotRegex(text, r"[*#/&%$€<>\[\]()_]")
                if not place.startswith("prompts.relance_dtmf"):
                    self.assertNotRegex(text.lower(), r"\bpress\b|\btapez\b|\bappuyez\b|\btouche")

    def test_the_caller_learns_that_it_is_a_machine_and_what_is_published(self):
        self.assertIn("not a person", self.q.prompt("announce", "en"))
        self.assertIn("intelligence artificielle", self.q.prompt("announce", "fr"))
        for lang, words in (("en", ("public", "phone number", "stop at any time")),
                            ("fr", ("publique", "numéro de téléphone", "arrêter à tout moment"))):
            for word in words:
                self.assertIn(word, self.q.prompt("consent_survey", lang))

    def test_the_number_announced_is_the_number_asked(self):
        self.assertEqual(len(self.q.steps), 8)
        self.assertIn("eight short questions", self.q.prompt("consent_survey", "en"))
        self.assertIn("huit questions courtes", self.q.prompt("consent_survey", "fr"))

    def test_option_codes_labels_and_keys(self):
        for step in self.q.steps:
            codes = [o.code for o in step.options]
            self.assertFalse(set(codes) & {"words", "dont_know", "refused"}, step.id)
            self.assertTrue(all(re.fullmatch(r"[a-z_]+", c) for c in codes), step.id)
            self.assertEqual([o.dtmf for o in step.options],
                             [str(n) for n in range(1, len(codes) + 1)], step.id)
            for lang in self.q.languages:
                labels = [label.lower() for o in step.options for label in o.labels[lang]]
                self.assertEqual(len(labels), len(set(labels)), f"{step.id}: a label used twice")

    def test_every_option_is_said_in_the_question(self):
        for step_id, words in (
                ("main_shop", {"en": ("supermarket", "market", "shop", "somewhere else"),
                               "fr": ("supermarché", "marché", "boutique", "ailleurs")}),
                ("price_change", {"en": ("more", "same", "less"),
                                  "fr": ("plus cher", "pareil", "moins cher")}),
                ("cut_first", {"en": ("meat or fish", "fruit and vegetables", "basics",
                                      "something else"),
                               "fr": ("viande", "fruits et légumes", "produits de base",
                                      "autre chose")})):
            step = self.q.step(step_id)
            for lang, expected in words.items():
                for word in expected:
                    self.assertIn(word, step.prompt(lang))
                    self.assertIn(word, step.prompt_court(lang))

    def test_numeric_questions(self):
        for step in self.q.steps:
            if step.type != "numeric":
                self.assertIsNone(step.number_phrases, step.id)
                continue
            self.assertLess(step.min, step.max)
            self.assertEqual(set(step.number_phrases), {"en", "fr"})
            for phrases in step.number_phrases.values():
                for phrase, value in phrases.items():
                    self.assertTrue(step.min <= value <= step.max, f"{step.id}: {phrase}")
        self.assertEqual(self.q.step("household_size").number_phrases["en"]["just me"], 1)
        self.assertEqual(self.q.step("veg_days").number_phrases["fr"]["tous les jours"], 7)

    def test_the_longest_skip_path_answers_enough_questions(self):
        conditional = [s for s in self.q.steps if s.ask_if]
        asked = len(self.q.steps) - len(conditional)
        self.assertGreaterEqual(asked / len(self.q.steps), 0.8)

    def test_it_is_not_listed_by_the_old_server(self):
        self.assertNotIn("food_pulse", {p.stem for p in QUESTIONNAIRES.glob("*.json")})

    def test_the_old_questionnaires_still_load(self):
        old = list(QUESTIONNAIRES.glob("*.json"))
        self.assertTrue(old)
        for path in old:
            q = Questionnaire.load(path)
            self.assertEqual(q.title_for("en"), q.id if not q.title else q.title.get("en", q.id))
            for step in q.steps:
                self.assertIsNone(step.number_phrases)
                self.assertIsNone(step.why_for(q.languages[0]))


if __name__ == "__main__":
    unittest.main()
