"""From the caller's words to a stored answer (docs/voice_design.md, sections 9, 10 and 17).

Numbers as people say them, the evidence checks, the interview desk, the tools of the model, the
fixed texts and the live results. Standard library only: no network, no key, no environment
variable, and no model. Where the model would speak, the test writes its tool call.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ndara.coding import RulesCoder  # noqa: E402
from ndara.corpus import CorpusWriter  # noqa: E402
from ndara.engine import InterviewEngine  # noqa: E402
from ndara.questionnaire import Questionnaire  # noqa: E402
from ndara.storage import Store  # noqa: E402
from ndara.voice import script  # noqa: E402
from ndara.voice.config import VoiceSettings  # noqa: E402
from ndara.voice.evidence import (  # noqa: E402
    asks_to_repeat,
    asks_why,
    check_consent,
    check_proposal,
    confirms,
    is_backchannel,
    is_erase_request,
    is_here,
    is_hesitation,
    is_nothing_to_change,
    is_plain_yes,
    is_small_talk,
    is_stop_request,
    language_request,
    may_answer,
    plain_answer,
    plain_consent,
    quote_matches,
    quoted_words,
    rules_opinion,
    says_no,
    without_quote,
)
from ndara.voice.interview import (  # noqa: E402
    InterviewDesk,
    close_orphans,
    erase_call,
    show_words,
)
from ndara.voice.quantities import number_words, spoken_numbers  # noqa: E402
from ndara.voice.results import RECENT_WORDS, results_so_far, words_waiting  # noqa: E402
from ndara.voice.tools import (  # noqa: E402
    MAX_SAY_WORDS,
    TOOLS,
    ToolRunner,
    check_input,
    safe_say,
    to_proposal,
)
from ndara.voice.types import (  # noqa: E402
    AnswerView,
    CallInfo,
    DeskReply,
    Heard,
    OpenQuestion,
    Proposal,
    ToolCall,
    Utterance,
)

Q = Questionnaire.load(ROOT / "data" / "questionnaires" / "voice" / "food_pulse.json")

FAMILY = "Me, my wife and three kids."


def window(*texts, lang="en", step_id=None, **more) -> Heard:
    """What the caller has said since the open question, one utterance per text."""
    return Heard(step_id, tuple(Utterance(t, lang, 10.0 + n) for n, t in enumerate(texts)), **more)


def number(step_id, value, quote="") -> Proposal:
    return Proposal(step_id, "number", number=float(value), quote=quote)


def option(step_id, code, quote="") -> Proposal:
    return Proposal(step_id, "option", option=code, quote=quote)


def words(step_id, quote) -> Proposal:
    return Proposal(step_id, "words", quote=quote)


# --------------------------------------------------------------------------
# Numbers as people say them
# --------------------------------------------------------------------------

class TestSpokenNumbers(unittest.TestCase):
    """Every row: the words, the values they can mean, a choice?, an estimate?"""

    def check(self, lang, rows, phrases=None):
        for text, values, choice, estimate in rows:
            with self.subTest(text=text):
                found = spoken_numbers(text, lang, phrases)
                self.assertEqual({round(v, 6) for v in found.values}, {float(v) for v in values})
                self.assertEqual((found.alternatives, found.approximate), (choice, estimate))

    def test_the_table_of_the_design(self):
        self.check("en", [
            ("about a hundred and twenty bucks", {120}, False, True),
            ("$1,250.50", {1250.5}, False, False),
            ("two fifty", {250, 2.5, 2, 50}, False, False),
            ("a couple of hundred", {200}, False, True),
            ("half a dozen", {6}, False, False),
            ("three or four", {3, 4}, True, False),
        ])
        self.check("fr", [
            ("une vingtaine", {20}, False, True),
            ("quatre-vingt-dix", {90}, False, False),
        ])

    def test_english(self):
        self.check("en", [
            ("There are four of us.", {4}, False, False),
            ("we're a family of 5", {5}, False, False),
            ("twenty five", {25}, False, False),
            ("a hundred fifty", {150}, False, False),
            ("three hundred and fifty five", {355}, False, False),
            ("one twenty five", {125, 1.25, 1, 25}, False, False),
            ("twelve hundred", {1200}, False, False),
            ("two thousand five hundred", {2500}, False, False),
            ("a grand", {1000}, False, False),
            ("1.5k", {1500}, False, False),
            ("two dozen", {24}, False, False),
            ("two and a half", {2.5}, False, False),
            ("one point five", {1.5}, False, False),
            ("45usd", {45}, False, False),
            ("4people", {4}, False, False),
            ("twice", {2}, False, False),
            ("all seven", {7}, False, False),
            ("80 dollars or so", {80}, False, True),
            ("fiftyish", {50}, False, True),
            ("at least 80", {80}, False, True),
        ])

    def test_french(self):
        self.check("fr", [
            ("on est quatre", {4}, False, False),
            ("soixante et onze", {71}, False, False),
            ("soixante-dix-sept", {77}, False, False),
            ("quatre vingt dix-neuf", {99}, False, False),
            ("cent vingt", {120}, False, False),
            ("deux cent cinquante", {250}, False, False),
            ("mille deux cents", {1200}, False, False),
            ("deux cinquante", {2.5, 2, 50}, False, False),
            ("120,50", {120.5}, False, False),
            ("1 250,50", {1250.5}, False, False),
            ("deux et demi", {2.5}, False, False),
            ("trois virgule cinq", {3.5}, False, False),
            ("une demi-douzaine", {6}, False, False),
            ("nonante", {90}, False, False),
            ("dans les 80 dollars", {80}, False, True),
            ("une centaine de dollars", {100}, False, True),
        ])

    def test_a_choice_is_not_an_answer(self):
        self.check("en", [
            ("between 50 and 60", {50, 60}, True, False),
            ("three, four", {3, 4}, True, False),
            ("three to five days", {3, 5}, True, False),
            ("3-4", {3, 4}, True, False),
            ("two or three hundred", {200, 300}, True, False),
            ("two, three hundred", {200, 300}, True, False),
            ("20, 25", {20, 25}, True, False),
            ("fifteen or fifty", {15, 50}, True, False),
            # The last number decides: here the caller has chosen.
            ("three or four, no, five", {3, 4, 5}, False, False),
            ("five, no, six", {5, 6}, False, False),
        ])
        self.check("fr", [
            ("trois ou quatre", {3, 4}, True, False),
            ("entre cinquante et soixante", {50, 60}, True, False),
            ("deux ou trois cents", {200, 300}, True, False),
            ("cinq, six", {5, 6}, True, False),
            ("4 à 5", {4, 5}, True, False),
        ])

    def test_side_by_side_estimates(self):
        for text, lang in (("fifty fifty five", "en"), ("seventy five eighty", "en"),
                           ("vingt vingt-cinq", "fr"), ("cinq six", "fr")):
            with self.subTest(text=text):
                self.assertTrue(spoken_numbers(text, lang).alternatives)

    def test_cents(self):
        # Whole dollars are asked, so the amount counts with and without its cents. The fifty alone
        # is never the amount.
        self.check("en", [
            ("120 dollars and 50 cents", {120, 120.5}, False, False),
            ("fifty cents", {0.5}, False, False),
        ])
        self.check("fr", [
            ("cent dollars et cinquante centimes", {100, 100.5}, False, False),
            ("120 dollars 50", {120, 120.5}, False, False),
            ("deux cents", {200}, False, False),
        ])

    def test_a_denied_number_is_not_a_value(self):
        self.check("en", [
            ("not four, five", {5}, False, False),
            ("it isn't four, it's five", {5}, False, False),
        ])
        self.check("fr", [("pas quatre, cinq", {5}, False, False)])

    def test_what_is_not_a_quantity(self):
        for text, lang in (
                ("no one", "en"), ("the one near my house", "en"), ("the 3rd", "en"),
                ("a few hundred", "en"), ("hundreds", "en"), ("a grand total", "en"),
                ("call me at 555-0199-22", "en"), ("on 12.10.2026", "en"), ("", "en"),
                ("un peu", "fr"), ("personne", "fr"), ("quelques centaines", "fr"),
                ("aucun", "fr")):
            with self.subTest(text=text):
                self.assertNotIn(1.0, spoken_numbers(text, lang).values)
                if "555" not in text:
                    self.assertEqual(spoken_numbers(text, lang).values, frozenset())

    def test_usual_answers_without_a_number(self):
        days, spent = Q.step("veg_days"), Q.step("food_spend_week")
        self.check("en", [
            ("every day", {7}, False, False),
            ("Never, really.", {0}, False, False),
            ("not once", {0}, False, False),               # the "once" is not a one
            ("almost every day", set(), False, False),     # not seven
            ("not every day", set(), False, False),
        ], days.number_phrases["en"])
        self.check("fr", [
            ("tous les jours", {7}, False, False),
            ("pas une fois", {0}, False, False),
            ("presque tous les jours", set(), False, False),
        ], days.number_phrases["fr"])
        self.check("fr", [("pas un dollar", {0}, False, False)], spent.number_phrases["fr"])

    def test_numbers_in_words_are_read_back_as_the_same_number(self):
        for lang in ("en", "fr"):
            for value in [*range(131), 199, 200, 201, 380, 381, 999, 1000, 1001, 1100, 1999, 2000,
                          3000, 6000, 80_000, 200_000, 999_999]:
                with self.subTest(lang=lang, value=value):
                    said = number_words(value, lang)
                    self.assertNotRegex(said, r"\d")
                    self.assertEqual(spoken_numbers(said, lang).values, {float(value)}, said)
        self.assertEqual(number_words(2.5, "en"), "2.5")


# --------------------------------------------------------------------------
# The quote
# --------------------------------------------------------------------------

class TestQuote(unittest.TestCase):
    def test_found(self):
        for quote, transcript in (
                ("the supermarket", "At the supermarket, mostly."),
                ("THE SUPERMARKET!", "at the supermarket"),
                ("four", "There are 4 of us."),            # digits and words are the same words
                ("5", "five, sorry"),
                ("wife and three kids", "Me, my wife, and 3 kids."),
                ("I go to the super market", "I go to the supermarket / to the super market"),
                ("one two three four five", "one two three four six")):      # 80 %
            with self.subTest(quote=quote):
                self.assertTrue(quote_matches(quote, transcript, "en"))
        self.assertTrue(quote_matches("a l epicerie", "À l’épicerie du coin", "fr"))

    def test_not_found(self):
        for quote, transcript in (
                ("five", "There are four of us."),
                ("", "There are four of us."),
                ("...", "There are four of us."),
                ("four", ""),
                ("us of four are there", "There are four of us."),           # another order
                ("at the market", "at the supermarket"),
                ("meat bread", "meat, then some fish, eggs, and later on a little bread")):
            with self.subTest(quote=quote):
                self.assertFalse(quote_matches(quote, transcript, "en"))

    def test_the_stored_words_are_those_of_the_transcript(self):
        heard = window("Hold on.", "Well, it's EGGS, by far.")
        self.assertEqual(quoted_words(heard, "it's eggs", "en"), "it's EGGS")
        self.assertEqual(quoted_words(heard, "it's eggs", "en", whole=True),
                         "Well, it's EGGS, by far.")
        self.assertEqual(quoted_words(heard, "nothing like that", "en"), heard.text())
        two = window("My wife and", "three kids, so five.")
        self.assertEqual(quoted_words(two, "my wife and three kids", "en"),
                         "My wife and / three kids")

    def test_without_the_words_used_for_a_correction(self):
        def left(quote, *texts):
            return without_quote(window(*texts), quote, "en").text()

        self.assertEqual(left("five, sorry", "Five, sorry. And at the supermarket."),
                         "And at the supermarket.")
        self.assertEqual(left("five", "Five."), "")
        self.assertEqual(left("five", "Five.", "The market."), "The market.")
        self.assertEqual(left("six people", "The market."), "The market.")
        # Said twice: the last one is the correction.
        self.assertEqual(left("five", "Five.", "I said five"), "Five. / I said")

    def test_what_is_left_may_answer_the_open_question(self):
        for step_id, text, expected in (
                ("main_shop", "And at the supermarket.", True),
                ("main_shop", "That's all.", False),
                ("main_shop", "I don't know.", True),
                ("main_shop", "", False),
                ("food_spend_week", "About ninety.", True),
                ("food_spend_week", "And we eat well.", False),
                ("veg_days", "And every day.", True),
                ("hardest_food", "And it would be eggs.", True),
                ("hardest_food", "Thank you.", False)):
            with self.subTest(step=step_id, text=text):
                self.assertIs(may_answer(Q.step(step_id), window(text), "en"), expected)


# --------------------------------------------------------------------------
# Choices
# --------------------------------------------------------------------------

class TestChoices(unittest.TestCase):
    def check(self, lang, rows):
        for step_id, text, expected in rows:
            with self.subTest(step=step_id, text=text):
                self.assertEqual(rules_opinion(Q.step(step_id), text, lang), expected)

    def test_one_option(self):
        self.check("en", [
            ("main_shop", "The super market.", "supermarket"),      # not the "market" inside it
            ("main_shop", "I go to the farmers market", "market"),
            ("price_change", "It hasn't changed", "same"),          # a label with its own "not"
            ("price_change", "Way more expensive", "more"),
            ("ate_less", "No, we didn't.", "no"),                   # both words say no
            ("cut_first", "Something else.", "other"),
        ])
        self.check("fr", [
            ("price_change", "moins cher", "less"),
            ("price_change", "Ça n'a pas changé", "same"),
            ("main_shop", "à l’épicerie", "small_shop"),
            ("ate_less", "Non, on n'a pas eu à le faire.", "no"),
        ])

    def test_an_option_that_is_ruled_out(self):
        self.check("en", [
            ("main_shop", "Not the supermarket, the market.", "market"),
            ("main_shop", "Not the supermarket.", None),
            ("main_shop", "It isn't a small shop.", None),
        ])
        self.check("fr", [
            ("main_shop", "Pas au supermarché, au marché.", "market"),
            ("price_change", "Pas plus cher.", None),
        ])

    def test_a_no_to_the_interviewer_is_not_a_negation(self):
        self.check("en", [("main_shop", "No, the market.", "market"),
                          ("main_shop", "I don't go to the market", None)])
        self.check("fr", [("main_shop", "Non, au marché.", "market")])

    def test_no_clear_option(self):
        self.check("en", [
            ("main_shop", "The market or the supermarket", None),
            ("main_shop", "At Wegmans", None),
            ("main_shop", "At Walmart", "supermarket"),
            ("price_change", "More or less the same", None),
            ("ate_less", "Yes and no", None),
            ("ate_less", "I'm not sure", None),
            ("cut_first", "The other day we stopped buying cheese", None),   # "other", in passing
        ])


# --------------------------------------------------------------------------
# The verdict on a proposal
# --------------------------------------------------------------------------

class TestCheckProposal(unittest.TestCase):
    def verdict(self, proposal, *texts, lang="en", heard=1.0, **more):
        return check_proposal(Q.step(proposal.step_id), proposal,
                              window(*texts, lang=lang, question_fraction=heard), lang, **more)

    def assertAccepted(self, verdict, *flags):
        self.assertTrue(verdict.ok, verdict)
        self.assertEqual(verdict.flags, flags)

    def assertRejected(self, verdict, reason):
        self.assertEqual((verdict.ok, verdict.reason, verdict.flags), (False, reason, ()))
        self.assertRegex(verdict.detail, r"^[A-Z].*\.$")       # a sentence, for the model

    # -- invented or unsupported --

    def test_nothing_was_said(self):
        self.assertRejected(self.verdict(number("household_size", 4, "four")), "nothing_heard")

    def test_invented_words(self):
        for proposal in (number("household_size", 4, "there are four"),
                         option("main_shop", "market", "the market"),
                         words("hardest_food", "eggs"),
                         Proposal("ate_less", "refused", quote="I would rather not say"),
                         Proposal("ate_less", "dont_know", quote="I don't know"),
                         number("household_size", 4, "")):
            with self.subTest(kind=proposal.kind, quote=proposal.quote):
                self.assertRejected(self.verdict(proposal, "Can you hear me?"), "quote_not_found")

    def test_a_number_that_nobody_said(self):
        for value, text in ((5, "There are four of us."), (5, FAMILY), (40, "Fourteen."),
                            (12050, "$120.50"), (7, "Almost every day."), (4, "Not four, five."),
                            (0, "I don't remember."), (50, "120 dollars and 50 cents")):
            with self.subTest(text=text, value=value):
                self.assertRejected(self.verdict(number("household_size", value, text), text),
                                    "number_not_heard")

    def test_a_missing_number_is_never_accepted(self):
        self.assertRejected(self.verdict(Proposal("household_size", "number", quote="four"),
                                         "four"), "number_not_heard")

    def test_a_choice_of_numbers(self):
        for value, text in ((3, "Three or four."), (55, "Between 50 and 60."),
                            (50, "Between 50 and 60."), (20, "Twenty, twenty-five.")):
            with self.subTest(text=text, value=value):
                self.assertRejected(self.verdict(number("food_spend_week", value, text), text),
                                    "alternatives")

    def test_an_option_against_the_words(self):
        self.assertRejected(self.verdict(option("main_shop", "market", "the supermarket"),
                                         "At the supermarket."), "conflict")
        self.assertRejected(self.verdict(option("ate_less", "yes", "no we didn't"),
                                         "No, we didn't."), "conflict")
        self.assertRejected(self.verdict(option("main_shop", "supermarket", "not the supermarket"),
                                         "Not the supermarket."), "conflict")
        self.assertRejected(self.verdict(option("price_change", "less", "plus cher"),
                                         "C'est plus cher.", lang="fr"), "conflict")

    def test_the_question_was_not_heard(self):
        proposal = number("household_size", 4, "four")
        self.assertRejected(self.verdict(proposal, "Four.", heard=0.49), "question_not_heard")
        # A correction is about an earlier question.
        self.assertAccepted(self.verdict(proposal, "Four.", heard=0.1, correction=True))

    # -- accepted --

    def test_plain_answers(self):
        for proposal, text in (
                (number("household_size", 4, "four of us"), "There are four of us."),
                (number("veg_days", 7, "every day"), "Every day."),
                (number("food_spend_week", 0, "nothing"), "Nothing."),
                (number("food_spend_week", 250, "two fifty"), "Two fifty."),
                (number("household_size", 6, "six"), "Five, no, six."),
                (option("main_shop", "supermarket", "supermarket"), "The supermarket."),
                (option("ate_less", "no", "we didn't"), "No, we didn't."),
                (words("hardest_food", "eggs"), "Eggs."),
                (Proposal("ate_less", "dont_know", quote="no idea"), "I have no idea."),
                (Proposal("ate_less", "refused", quote="skip"), "Skip that one.")):
            with self.subTest(text=text):
                self.assertAccepted(self.verdict(proposal, text))

    def test_a_choice_that_was_not_named(self):
        """The model may read it well or badly: the code cannot tell, so nothing is recorded
        before the caller has said yes to it."""
        for chosen, text, lang in (
                (option("main_shop", "supermarket", "with the big parking lot"),
                 "The one with the big parking lot.", "en"),
                (option("main_shop", "supermarket", "can you hear me now"),
                 "Can you hear me now?", "en"),
                (option("price_change", "less", "it's crazy"), "Honestly, it's crazy.", "en"),
                (option("ate_less", "yes", "plenty to eat"), "We always have plenty to eat.", "en"),
                (option("ate_less", "no", "on se débrouille"), "On se débrouille.", "fr")):
            with self.subTest(text=text):
                self.assertRejected(self.verdict(chosen, text, lang=lang), "not_named")
                self.assertRejected(self.verdict(chosen, text, lang=lang, correction=True),
                                    "not_named")
                self.assertAccepted(self.verdict(chosen, text, lang=lang, confirmed=True),
                                    "read_back", "interpreted")

    def test_flags(self):
        self.assertAccepted(self.verdict(number("food_spend_week", 120, "120"),
                                         "Around 120, I'd say."), "approximate")
        self.assertAccepted(self.verdict(number("household_size", 4, "four"), "Four.", heard=0.8),
                            "question_cut")
        over = Heard("household_size", (Utterance("Four.", "en", 1.0, over_speech=True),),
                     question_fraction=0.6)
        self.assertAccepted(
            check_proposal(Q.step("household_size"), number("household_size", 4, "four"), over,
                           "en"), "barge_in", "question_cut")

    def test_a_correction_is_judged_on_its_own_sentence(self):
        text = "Five, sorry, not four. And I spent 120 dollars at the market."
        size = Q.step("household_size")
        for value, ok in ((5, True), (120, False), (4, False)):
            with self.subTest(value=value):
                verdict = check_proposal(size, number("household_size", value, "five, sorry"),
                                         window(text), "en", correction=True)
                self.assertIs(verdict.ok, ok)
        text = "Actually it's the market. The supermarket is where I work."
        shop = option("main_shop", "market", "it's the market")
        self.assertAccepted(self.verdict(shop, text, correction=True))
        self.assertRejected(self.verdict(option("main_shop", "supermarket", "it's the market"),
                                         text, correction=True), "conflict")

    def test_the_words_may_come_in_several_utterances(self):
        self.assertAccepted(self.verdict(number("household_size", 4, "there are four"),
                                         "There are", "uh, four."))


class TestReadBack(unittest.TestCase):
    """The interviewer has said a value back. Do the next words agree?"""

    def check(self, proposal, lang, agree, disagree):
        step = Q.step(proposal.step_id)
        for texts, expected in [*((t, True) for t in agree), *((t, False) for t in disagree)]:
            texts = (texts,) if isinstance(texts, str) else texts
            with self.subTest(texts=texts):
                heard = window(*texts, lang=lang).utterances
                self.assertIs(confirms(step, proposal, heard, lang), expected)

    def test_a_number(self):
        self.check(number("household_size", 5), "en", agree=[
            "Yes.", "Um, yes.", "Exactly.", "That's right.", "Mm-hmm.", "Five.",
            "That's what I said.",
            f"Yes, {FAMILY}", "Yes, not counting the baby.", "We are five, not four.",
            ("No.", "Yes, five."),
        ], disagree=[
            "No.", "No, six.", "Nope, four.", "Nah.", "Six.", "Yes, six.", "Yeah no, six.",
            "Yes, five. No, six.", "That's not right.", "I didn't say that.", "I don't think so.",
            "Wrong.", "I don't know.", "Five or six.", "What?", "Can you repeat that?", "Um.", (),
            ("No", "six"), ("Yes", "No, wait."), "Okay, but that's not right.",
        ])

    def test_a_number_in_french(self):
        self.check(number("household_size", 5), "fr", agree=[
            "Oui.", "C'est ça.", "Voilà.", "Oui, cinq.", "Oui, moi, ma femme et trois enfants.",
        ], disagree=[
            "Non.", "Non, six.", "C'est pas ça.", "Pas exactement.", "C'est faux.", "Comment ?",
            "Je ne sais pas.", "Oui, on est six.", "Euh.",
        ])

    def test_an_option(self):
        self.check(option("main_shop", "market"), "en",
                   agree=["Yes.", "The market.", "Yes, I go there on Sundays."],
                   disagree=["No.", "No, the supermarket.", "Yes, the supermarket.",
                             "Not the market."])

    def test_a_yes_is_a_value_for_a_yes_or_no_question(self):
        # "So nobody ate less?" "No." The no agrees.
        self.check(option("ate_less", "no"), "en",
                   agree=["No.", "No, nobody did.", "That's right."],
                   disagree=["Yes.", "Yes, we did."])
        self.check(option("ate_less", "yes"), "en",
                   agree=["Yes.", "Yes, we did."], disagree=["No.", "No, we didn't."])

    def test_a_confirmed_value_is_accepted_and_flagged(self):
        step, heard = Q.step("household_size"), window(FAMILY, "Yes.")
        verdict = check_proposal(step, number("household_size", 5, "my wife and three kids"), heard,
                                 "en", confirmed=True)
        self.assertEqual((verdict.ok, verdict.flags), (True, ("read_back",)))
        # What was said word for word does not need the flag.
        verdict = check_proposal(step, number("household_size", 5, "five"),
                                 window(FAMILY, "Yes, five."), "en", confirmed=True)
        self.assertEqual((verdict.ok, verdict.flags), (True, ()))
        # Even confirmed, the quote must be real.
        verdict = check_proposal(step, number("household_size", 5, "we are five"), heard, "en",
                                 confirmed=True)
        self.assertEqual(verdict.reason, "quote_not_found")


# --------------------------------------------------------------------------
# Consent, and the phrases understood without the model
# --------------------------------------------------------------------------

class PhraseCase(unittest.TestCase):
    def check(self, rule, lang, rows):
        for expected, texts in rows.items():
            for text in texts:
                with self.subTest(text=text):
                    self.assertIs(rule(text, lang), expected)


class TestConsentWords(PhraseCase):
    def test_a_plain_yes_or_no(self):
        self.check(plain_consent, "en", {
            True: ["Yes.", "yeah, sure", "Okay", "I agree", "yes please", "no problem", "I do",
                   "Um, yes.", "Yes, I agree to take part.", "Sure, why not.", "Yes, it's fine"],
            False: ["No.", "No, thank you.", "I don't agree", "not now", "Absolutely not",
                    "of course not", "I'd rather not", "No, I'm good", "no, it's okay"],
            None: ["", "Hello?", "maybe", "I guess so", "Yes, but who are you?", "Why not?",
                   "yes no", "It's okay", "I'm busy", "one", "mm-hmm", "Is it free?"],
        })
        self.check(plain_consent, "fr", {
            True: ["Oui.", "d'accord", "Oui, j'accepte de participer.", "pas de problème",
                   "bien sûr que oui"],
            False: ["non merci", "je ne veux pas", "je suis pas d'accord", "bien sûr que non",
                    "absolument pas"],
            None: ["peut-être", "oui mais qui êtes-vous ?", "si"],
        })

    def agrees(self, quote, *texts, lang="en"):
        return check_consent(True, quote, window(*texts, lang=lang), lang).ok

    def test_a_yes_in_unusual_words(self):
        for quote, texts, lang in (
                ("I'd be happy to help", ["I'd be happy to help you out."], "en"),
                ("I have five minutes", ["Okay, I have five minutes."], "en"),
                ("I'll do it", ["Okay okay, I'll do it."], "en"),
                ("yes", ["Yes, but who are you?"], "en"),
                ("yes", ["Yes, but I'm not a customer."], "en"),
                ("all right", ["No.", "Well, all right then."], "en"),
                ("fire away", ["Fire away."], "en"),
                ("let's do it", ["Maybe later.", "Oh well, okay, let's do it then."], "en"),
                ("je vous écoute", ["Oui, je vous écoute."], "fr"),
                ("ça marche", ["Allez, ça marche pour moi."], "fr"),
                ("posez vos questions", ["Allez, posez vos questions."], "fr")):
            with self.subTest(texts=texts):
                self.assertTrue(self.agrees(quote, *texts, lang=lang))

    def test_a_yes_needs_a_word_that_says_yes(self):
        """Whatever the model believes, these are no agreement to have one's words published."""
        for lang, texts in {
            "en": ("Maybe later.", "I'd have to ask my wife.", "Take me off your list.",
                   "You can take me off your list.", "I would have to ask my wife.", "I guess so.",
                   "I'm fine, thanks.", "I will think about it.", "Great, another robot.",
                   "Sure, maybe later.", "Okay, call me back tomorrow.", "Can you hear me now",
                   "Yes, but I'm busy, call me back."),
            "fr": ("Peut-être plus tard.", "Je dois demander à ma femme.",
                   "Vous pouvez me retirer de la liste.", "Oui, mais rappelez-moi demain.",
                   "D'accord, on verra."),
        }.items():
            for text in texts:
                with self.subTest(text=text):
                    self.assertFalse(self.agrees(text, text, lang=lang))
        # Only the yes is quoted, and what puts it off comes in the next breath.
        self.assertFalse(self.agrees("yes", "Yes, maybe later."))
        self.assertFalse(self.agrees("sure", "Sure.", "But I have to ask my husband first."))

    def test_a_plain_yes_to_what_was_said_back(self):
        self.check(is_plain_yes, "en", {
            True: ["Yes.", "Yep, that's right.", "Right", "Exactly.", "Mm-hmm.", "Um, yes please."],
            False: ["Yes?", "No.", "Yes, the market.", "Yes, but not always.", "Um.", ""]})
        self.check(is_plain_yes, "fr", {
            True: ["Oui, c'est ça.", "Voilà.", "Exact."], False: ["Non.", "C'est pas ça.", "Euh"]})

    def test_what_is_not_a_yes(self):
        for quote, texts, lang in (
                ("agree", ["I don't agree."], "en"),
                ("sure", ["I'm not sure."], "en"),
                ("nah", ["Nah."], "en"),
                ("I agree", ["Do I agree?"], "en"),
                ("do I agree", ["Do I agree"], "en"),                # no question mark
                ("how long does it take", ["How long does it take"], "en"),
                ("yes", ["Do I have to say yes or no?"], "en"),
                ("hello", ["Hello."], "en"),
                ("what", ["What?"], "en"),
                ("yes", ["Sure."], "en"),                            # not their words
                ("yes", ["Yes. Actually, no."], "en"),
                ("yes", ["Yes.", "No, wait."], "en"),
                ("work for me", ["That doesn't work for me."], "en"),
                ("bien sûr", ["Bien sûr que non."], "fr"),
                ("d'accord", ["D'accord.", "Euh, non."], "fr")):
            with self.subTest(texts=texts):
                self.assertFalse(self.agrees(quote, *texts, lang=lang))

    def test_a_no_read_by_the_model(self):
        for quote, texts, ok in (
                ("I'm driving right now", ["I'm driving right now."], True),
                ("yes sure", ["Yes, sure."], False),
                ("no", ["Who is this?"], False),
                ("hello", ["Hello?"], False)):
            with self.subTest(texts=texts):
                self.assertIs(check_consent(False, quote, window(*texts), "en").ok, ok)
        self.assertEqual(check_consent(True, "yes", window(), "en").reason, "nothing_heard")


class TestEraseWords(PhraseCase):
    """This one cannot be undone: a question, a remark or an answer must never pass for it."""

    def test_english(self):
        self.check(is_erase_request, "en", {
            True: ["Delete my answers.", "Please erase everything.", "Can you delete my answers?",
                   "No, stop, delete all my answers", "I want you to delete everything I told you",
                   "I'd like to erase my data, please", "I want my answers deleted",
                   "Forget everything I said.", "Erase all of it", "Delete the recording now",
                   "Please remove my answers from your page"],
            False: ["Do you delete my data after the call?", "Will you delete everything?",
                    "Can I delete my answers later?", "How do I delete my answers?",
                    "What happens if I ask you to delete my answers?", "Don't delete my answers",
                    "I don't want to delete my answers", "I forget everything",
                    "I always forget everything", "We had to remove meat from everything",
                    "Delete my last answer", "Delete it", "Forget it",
                    "Forget what I said, it's four", "Forget the survey",
                    "I had to delete the app that has my information", "Delete all meat",
                    "They forgot everything I ordered"],
        })

    def test_french(self):
        self.check(is_erase_request, "fr", {
            True: ["Effacez mes réponses.", "Supprimez tout, s'il vous plaît.",
                   "Pouvez-vous effacer mes réponses ?", "Je veux que vous effaciez mes réponses",
                   "Vous pouvez tout effacer", "Effacez tout ce que j'ai dit", "Oubliez tout"],
            False: ["Est-ce que vous effacez mes réponses après ?", "Comment effacer mes réponses",
                    "N'effacez pas mes réponses", "J'oublie tout", "J'efface tout",
                    "J'ai supprimé tout le poisson", "On a dû supprimer la viande et tout",
                    "Effacez ma dernière réponse", "Oubliez l'enquête"],
        })


class TestOtherPhrases(PhraseCase):
    def test_stop(self):
        self.check(is_stop_request, "en", {
            True: ["Stop.", "No, stop.", "Okay, bye.", "I have to go now, sorry", "Hang up please",
                   "I don't want to do this anymore", "I'd like to end the call",
                   "Let's stop here, thank you"],
            False: ["We had to stop buying meat", "We stopped", "Enough.", "I have to go to work",
                    "They stopped me", "I go to the bus stop shop", "", "no"],
        })
        self.check(is_stop_request, "fr", {
            True: ["Arrêtez.", "Non, on arrête là", "Au revoir", "Je veux raccrocher"],
            False: ["On a arrêté la viande", "Je ne veux plus de poisson", "non"],
        })

    def test_another_language(self):
        for lang, other, yes, no in (
                ("en", "fr", ["In French, please", "Do you speak French?", "en français",
                              "je ne parle pas anglais", "I don't speak English",
                              "Can we do this in French?"],
                 ["French fries", "I don't speak French", "The French bakery", "no", ""]),
                ("fr", "en", ["En anglais, s'il vous plaît", "Do you speak English?",
                              "je ne parle pas français", "English please"],
                 ["Je ne parle pas anglais", "des muffins anglais", "oui"])):
            for text in yes:
                with self.subTest(text=text):
                    self.assertEqual(language_request(text, lang), other)
            for text in no:
                with self.subTest(text=text):
                    self.assertIsNone(language_request(text, lang))

    def test_the_final_review(self):
        self.check(is_nothing_to_change, "en", {
            True: ["No.", "No, that's all.", "Nothing, thank you", "I'm good", "We're good, bye",
                   "no I don't think so", "No, it's fine", "That's it, thanks",
                   "I don't want to change anything", "no problem"],
            False: ["Yes.", "The first one", "No, the first one", "Yes, the market", "okay", ""],
        })
        self.check(is_nothing_to_change, "fr", {
            True: ["Non.", "Non merci", "C'est tout, merci", "Non, ça va", "Rien",
                   "je ne veux rien changer"],
            False: ["Oui", "La première", "Non, la première"],
        })

    def test_a_no_to_what_was_said_back(self):
        self.check(says_no, "en", {
            True: ["No.", "Uh, no", "That's not right", "Not exactly", "wrong"],
            False: ["Yes", "no problem", "Yes, not counting the baby", "Exactly", "Four"],
        })
        self.check(says_no, "fr", {
            True: ["Ben non", "c'est faux", "pas exactement"], False: ["voilà", "pas de problème"]})

    def test_listening_is_not_answering(self):
        self.check(is_backchannel, "en", {
            True: ["Okay.", "mm-hmm", "yeah", "I see", "uh-huh, right"],
            False: ["Okay, four", "right?", "no", "", "sure thing buddy"]})
        self.check(is_backchannel, "fr", {True: ["d'accord", "oui oui"], False: ["non", "un"]})

    def test_thinking_is_not_answering_either(self):
        self.check(is_hesitation, "en", {
            True: ["Um.", "Hmm...", "Well, let me see.", "So, uh"],
            False: ["Yes.", "Okay.", "Mm-hmm.", "Huh?", "Well, four.", ""]})
        self.check(is_hesitation, "fr", {
            True: ["Euh...", "Alors, voyons."], False: ["Oui.", "Euh, quatre.", "Mm-hmm"]})

    def test_the_reply_to_are_you_still_there(self):
        self.check(is_here, "en", {
            True: ["Yes.", "Yes, I'm still here.", "Hello?", "I'm here, sorry.", "Mm-hmm.",
                   "Okay, go ahead."],
            False: ["No.", "Yes, the supermarket.", "The supermarket.", "Um.", ""]})
        self.check(is_here, "fr", {
            True: ["Oui.", "Oui, je suis toujours là.", "Allô ?"], False: ["Au marché.", "Non."]})

    def test_small_talk_over_the_announcement(self):
        self.check(is_small_talk, "en", {
            True: ["Hello?", "Oh, okay.", "Hi", "Bonjour ?"],
            False: ["Yes.", "Yeah, sure", "Who is this?", "Stop", "No"]})

    def test_why_and_again(self):
        self.check(asks_why, "en", {
            True: ["Why?", "But why do you ask?", "What is that for?"],
            False: ["Why not", "I don't know why", "Four"]})
        self.check(asks_why, "fr", {True: ["Pourquoi ?", "À quoi ça sert ?"],
                                    False: ["Pourquoi pas", "quatre"]})
        self.check(asks_to_repeat, "en", {
            True: ["Pardon?", "Can you repeat that?", "Sorry?", "What was the question again?",
                   "Can you repeat the question, please?", "Come again?"],
            False: ["Eggs", "What do you mean by household?", ""]})
        self.check(asks_to_repeat, "fr", {
            True: ["Comment ?", "Vous pouvez répéter la question ?"], False: ["Quatre"]})


# --------------------------------------------------------------------------
# Plain answers, when the model is down
# --------------------------------------------------------------------------

class TestPlainAnswer(unittest.TestCase):
    """The value that the rules record alone, or None when the words need the model."""

    def check(self, lang, step_id, rows):
        for text, expected in rows.items():
            with self.subTest(step=step_id, text=text):
                found = plain_answer(Q.step(step_id), text, lang)
                if found is None:
                    self.assertIsNone(expected)
                    continue
                value = {"option": found.option, "number": found.number}.get(found.kind, found.kind)
                self.assertEqual(value, expected)
                self.assertEqual((found.step_id, found.quote), (step_id, text.strip()))

    def test_household_size(self):
        self.check("en", "household_size", {
            "Four.": 4, "There are four of us.": 4, "Just me.": 1, "I live alone": 1,
            "about five": 5, "Five, including me": 5, "I don't know": "dont_know",
            "Skip": "refused",
            "Three or four": None, FAMILY: None, "Me and two people": None,
            "Just me and my family": None, "Two people and me": None, "Four people with me": None,
            "Four?": None, "Why do you ask": None, "Five. Sorry, six.": None, "": None})
        self.check("fr", "household_size", {
            "On est quatre.": 4, "Six, avec moi": 6, "Juste moi": 1, "je passe": "refused",
            "moi et deux personnes": None, "Trois ou quatre": None})

    def test_amounts_and_days(self):
        self.check("en", "food_spend_week", {
            "About a hundred and twenty bucks.": 120, "Nothing": 0, "We spent like 90": 90,
            "Two fifty": None, "Too much": None, "Not much": None, "Eighty people": None,
            "120 dollars and 50 cents": None})
        self.check("en", "veg_days", {
            "Every day": 7, "Never": 0, "Twice": 2, "Three days": 3, "Almost every day": None,
            "Once or twice": None, "Five people": None, "Not once": 0})
        self.check("fr", "veg_days", {"Tous les jours": 7, "Presque tous les jours": None,
                                      "Deux fois": 2, "Cinq personnes": None})

    def test_choices(self):
        self.check("en", "main_shop", {
            "The supermarket.": "supermarket", "Number two": "market", "Two": "market",
            "Not the supermarket": None, "Supermarket or market": None, "Wegmans": None,
            "I don't know": "dont_know", "somewhere else": "other", "Nine": None})
        self.check("en", "price_change", {
            "Way more": "more", "Prices went up": "more", "They went up": "more", "Cheaper": "less",
            "No change": "same", "More or less": None})
        self.check("fr", "price_change", {
            "Beaucoup plus cher": "more", "Ça a augmenté": "more", "Les prix ont baissé": "less",
            "Ça n'a pas changé": "same", "Plus ou moins pareil": None, "Cher": None})

    def test_yes_or_no(self):
        self.check("en", "ate_less", {
            "Yes.": "yes", "Yes, we did.": "yes", "No, thank God.": "no", "No, we didn't": "no",
            "Never": "no", "Yes, my mother did": None, "No, but my mother did": None,
            "Not really": "no", "We did": "yes", "We did not": "no", "I don't think so.": "no",
            "We manage": None, "Yes and no": None, "Next question": "refused", "One": "yes"})
        self.check("fr", "ate_less", {"Oui, malheureusement": "yes", "Non, jamais": "no",
                                      "Oui et non": None})

    def test_an_open_question_takes_words_but_not_a_question_or_a_remark(self):
        self.check("en", "hardest_food", {
            "Eggs, for sure": "words", "I'd say beef": "words", "I don't know": "dont_know",
            "What do you mean?": None, "why": None, "Okay": None, "Stop": None, "Um": None,
            "Delete my answers": None})
        self.check("fr", "hardest_food", {"C'est le riz": "words", "Quel aliment": None})


# --------------------------------------------------------------------------
# The interview desk
# --------------------------------------------------------------------------

PLAIN = {
    "household_size": (number("household_size", 4, "four"), "There are four of us."),
    "main_shop": (option("main_shop", "supermarket", "the supermarket"), "The supermarket."),
    "food_spend_week": (number("food_spend_week", 120, "a hundred and twenty"),
                        "A hundred and twenty."),
    "price_change": (option("price_change", "more", "more"), "More."),
    "ate_less": (option("ate_less", "yes", "yes"), "Yes."),
    "cut_first": (option("cut_first", "meat_fish", "meat"), "Meat."),
    "veg_days": (number("veg_days", 3, "three"), "Three."),
    "hardest_food": (words("hardest_food", "eggs"), "Eggs."),
}
NO = {"ate_less": (option("ate_less", "no", "no"), "No.")}


class DeskCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.engine = InterviewEngine(self.store, Q, RulesCoder(),
                                      CorpusWriter(self.store, Path(folder.name)),
                                      offer_corpus=False)
        self.events = []
        self.desk = self.new_desk()

    def new_desk(self, language="en", *, caller="r_caller", public_words=True, demo=True,
                 ref="c_test2345"):
        call = CallInfo(ref, "CA" + "0" * 32, "VX" + "0" * 32, caller, language, demo)
        return InterviewDesk(self.engine, call, public_words=public_words,
                             emit=lambda kind, data: self.events.append((kind, data)))

    async def agreed(self, language="en", **more):
        """The caller has heard the announcement and agreed."""
        self.desk = self.new_desk(language, **more)
        await self.desk.start()
        await self.desk.announcement_heard()
        reply = await self.desk.record_consent(True, window("Yes.", lang=language), path="rules")
        self.assertEqual(reply.question.step_id, "household_size")
        self.events.clear()
        return self.desk

    async def up_to(self, step_id=None, answers=None):
        """Answer the open questions plainly, up to `step_id` (not answered) or to the end."""
        answers = {**PLAIN, **(answers or {})}
        while (question := await self.desk.question()) and question.step_id != step_id:
            proposal, text = answers[question.step_id]
            reply = await self.desk.answer(proposal, window(text))
            self.assertTrue(reply.ok, reply)
        self.events.clear()

    def stored(self):
        return self.store.get_interview(self.desk.interview_id)

    def turns(self, step_id=None):
        return [t for t in self.store.turns(self.desk.interview_id) if step_id in (None, t.step_id)]

    def rows(self):
        tables = [r[0] for r in self.store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {t: [tuple(r) for r in self.store.conn.execute(f"SELECT * FROM {t}")]
                for t in tables}

    async def assertRefused(self, reason, request, event=None):
        """The desk says no, nothing at all is written, and the page is told why."""
        before = self.rows()
        self.events.clear()
        reply = await request
        self.assertEqual((reply.ok, reply.reason, reply.recorded), (False, reason, None))
        self.assertEqual(self.rows(), before, "a refusal must not write anything")
        self.assertEqual(self.events, [("answer.rejected", event)] if event else [])
        return reply


class TestDeskOpening(DeskCase):
    async def test_the_three_parts_of_the_opening(self):
        for lang, other in (("en", "fr"), ("fr", "en")):
            with self.subTest(lang=lang):
                announcement, hint, consent = self.new_desk(lang).opening()
                self.assertEqual(announcement.text, Q.prompt("announce", lang))
                self.assertEqual((hint.text, hint.language),
                                 (script.phrase("other_language_hint", other), other))
                self.assertEqual((consent.kind, consent.text),
                                 ("consent", Q.prompt("consent_survey", lang)))
                # A yes given in the middle of a sentence is not a consent: nothing can be cut.
                self.assertFalse(any(i.interruptible for i in (announcement, hint, consent)))
                self.assertTrue(consent.preemptible)

    async def test_no_consent_before_the_announcement_was_heard(self):
        await self.desk.start()
        await self.assertRefused("not_announced", self.desk.record_consent(
            True, window("Yes."), path="rules"))

    async def test_a_yes(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        reply = await self.desk.record_consent(True, window("Yes."), path="rules")
        self.assertTrue(reply.ok)
        self.assertEqual((reply.question.position, reply.question.total), (1, 8))
        self.assertEqual(reply.question.text, Q.step("household_size").prompt("en"))
        self.assertEqual(self.events, [("call.consent", {"granted": True, "method": "voice"})])
        self.assertEqual(self.stored().consent_survey, "granted")

    async def test_a_yes_read_by_the_model_is_checked(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        for quote, text in (("agree", "I don't agree."), ("yes", "Do I have to say yes?"),
                            ("I agree", "What is this about?"), ("I guess so", "I guess so."),
                            ("maybe later", "Maybe later.")):
            with self.subTest(text=text):
                await self.assertRefused("consent_unclear", self.desk.record_consent(
                    True, window(text), quote=quote))
        self.assertEqual(self.stored().consent_survey, "pending")
        reply = await self.desk.record_consent(True, window("Go on, fire away."),
                                               quote="fire away")
        self.assertEqual(reply.question.step_id, "household_size")

    async def test_a_refusal_keeps_no_word_and_closes_the_interview(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        reply = await self.desk.record_consent(
            False, window("No, leave my grandmother alone."), quote="leave my grandmother alone")
        self.assertEqual((reply.ok, reply.finished, reply.question), (True, True, None))
        self.assertEqual(reply.closing_text, Q.prompt("refusal_ack", "en"))
        self.assertEqual(self.events, [("call.consent", {"granted": False, "method": "voice"})])
        self.assertEqual(await self.desk.disposition(), "refusal")
        self.assertEqual((self.stored().consent_survey, self.turns()), ("refused", []))
        # The goodbye promises it: "none of your words were kept".
        self.assertNotIn("grandmother", str(self.rows()))

        # Nothing can be recorded after a no, whatever the model proposes.
        proposal, text = PLAIN["household_size"]
        await self.assertRefused("closed", self.desk.answer(proposal, window(text)),
                                 {"step_id": "household_size", "reason": "closed"})
        await self.assertRefused("closed", self.desk.record_consent(
            True, window("Yes."), path="rules"))
        self.assertIsNone(await self.desk.question())

    async def test_a_key_is_a_consent_too(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        reply = await self.desk.record_consent(True, window("Hello?"), method="dtmf", path="keypad")
        self.assertTrue(reply.ok)
        self.assertEqual(self.events, [("call.consent", {"granted": True, "method": "dtmf"})])
        self.assertNotIn("Hello", str(self.rows()))


class TestDeskAnswers(DeskCase):
    async def test_an_answer_in_free_speech(self):
        await self.agreed()
        heard = window("Uh, there are 4 of us, I think.", question_fraction=1.0, probes=1,
                       asked_at="2026-12-28T10:00:00+00:00", asked_clock=8.0)
        reply = await self.desk.answer(number("household_size", 4, "four of us"), heard)
        self.assertTrue(reply.ok)
        self.assertEqual(reply.question.step_id, "main_shop")
        self.assertFalse(reply.same_question)
        self.assertEqual(self.events, [("answer.recorded", {
            "step_id": "household_size", "kind": "number", "code": "__num__", "number": 4.0,
            "label": "4", "unit": None, "method": "voice", "path": "llm",
            "flags": ["approximate"]})])
        turn, = self.turns()
        # The stored words are those of the transcript, never the quote of the model.
        self.assertEqual(turn.raw_text, "Uh, there are 4 of us, I think.")
        self.assertEqual((turn.value_num, turn.confidence, turn.relances), (4.0, None, 1))
        self.assertEqual((turn.asked_at, turn.duration_ms), ("2026-12-28T10:00:00+00:00", 2000))

    async def test_nothing_is_written_when_the_words_do_not_support_it(self):
        await self.agreed()
        four = window("There are four of us.")
        for reason, proposal, heard in (
                ("number_not_heard", number("household_size", 7, "four of us"), four),
                ("quote_not_found", number("household_size", 7, "we are seven"), four),
                ("nothing_heard", number("household_size", 4, "four"), window()),
                ("question_not_heard", number("household_size", 4, "four"),
                 window("Four.", question_fraction=0.3)),
                ("alternatives", number("household_size", 3, "three"), window("Three or four.")),
                ("out_of_range", number("household_size", 50, "fifty"), window("Fifty.")),
                ("not_current", option("main_shop", "supermarket", "supermarket"),
                 window("The supermarket.")),
                ("unknown_step", number("income", 4, "four"), four),
                ("need_number", option("household_size", "four", "four"), four)):
            with self.subTest(reason=reason):
                reply = await self.assertRefused(
                    reason, self.desk.answer(proposal, heard),
                    {"step_id": proposal.step_id, "reason": reason})
                self.assertEqual(reply.question.step_id, "household_size")
                self.assertTrue(reply.same_question and reply.detail)

    async def test_an_answer_before_consent(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        proposal, text = PLAIN["household_size"]
        await self.assertRefused("no_consent", self.desk.answer(proposal, window(text)),
                                 {"step_id": "household_size", "reason": "no_consent"})

    async def test_an_unknown_code(self):
        await self.agreed()
        await self.up_to("main_shop")
        await self.assertRefused(
            "unknown_code", self.desk.answer(option("main_shop", "hypermarket", "Wegmans"),
                                             window("At Wegmans.")),
            {"step_id": "main_shop", "reason": "unknown_code"})
        await self.assertRefused(
            "conflict", self.desk.answer(option("main_shop", "market", "the supermarket"),
                                         window("The supermarket.")),
            {"step_id": "main_shop", "reason": "conflict"})

    async def test_a_household_that_must_be_counted(self):
        # Nobody said "five". It is refused once, said back, and accepted after a yes.
        await self.agreed()
        five = number("household_size", 5, "my wife and three kids")
        await self.assertRefused("number_not_heard", self.desk.answer(five, window(FAMILY)),
                                 {"step_id": "household_size", "reason": "number_not_heard"})
        # The model insists without a word from the caller.
        await self.assertRefused("number_not_heard", self.desk.answer(five, window(FAMILY)),
                                 {"step_id": "household_size", "reason": "number_not_heard"})
        reply = await self.desk.answer(five, window(FAMILY, "Yes."))
        self.assertEqual((reply.recorded.number, reply.recorded.flags), (5.0, ("read_back",)))
        self.assertEqual(self.turns()[0].raw_text, f"{FAMILY} / Yes.")

    async def test_insisting_is_not_a_confirmation(self):
        # No number at all in these words, and nothing new from the caller between two proposals.
        await self.agreed()
        heard = window("My wife, the kids and me.")
        rejected = {"step_id": "household_size", "reason": "number_not_heard"}
        for _ in range(3):
            await self.assertRefused("number_not_heard", self.desk.answer(
                number("household_size", 4, "my wife, the kids and me"), heard), rejected)
        # A yes to four is not a yes to six.
        await self.assertRefused("number_not_heard", self.desk.answer(
            number("household_size", 6, "yes"), window("My wife, the kids and me.", "Yes.")),
            rejected)

    async def test_one_yes_is_enough_when_the_interviewer_said_the_number_first(self):
        # "So five people, counting you?" came before any proposal.
        await self.agreed()
        self.desk.said_back("So five people, counting you?", window(FAMILY))
        reply = await self.desk.answer(number("household_size", 5, "my wife and three kids"),
                                       window(FAMILY, "Yes."))
        self.assertEqual((reply.recorded.number, reply.recorded.flags), (5.0, ("read_back",)))

    async def test_a_yes_confirms_only_what_was_said_back(self):
        await self.agreed()
        rejected = {"step_id": "household_size", "reason": "number_not_heard"}
        self.desk.said_back("So five people, counting you?", window(FAMILY))
        for value, *texts in ((6, FAMILY, "Yes."), (5, FAMILY), (5, FAMILY, "No, wait."),
                              (5, FAMILY, "Sorry?")):
            with self.subTest(value=value, texts=texts):
                await self.assertRefused("number_not_heard", self.desk.answer(
                    number("household_size", value, "my wife and three kids"), window(*texts)),
                    rejected)

    async def test_a_no_to_what_was_said_back(self):
        await self.agreed()
        five = number("household_size", 5, "my wife and three kids")
        await self.desk.answer(five, window(FAMILY))
        heard = window(FAMILY, "No, six. My mother lives with us.")
        await self.assertRefused("number_not_heard", self.desk.answer(five, heard),
                                 {"step_id": "household_size", "reason": "number_not_heard"})
        reply = await self.desk.answer(number("household_size", 6, "no, six"), heard)
        self.assertEqual((reply.recorded.number, reply.recorded.flags), (6.0, ()))

    async def test_a_value_said_back_does_not_wait_for_another_question(self):
        await self.agreed()
        self.desk.said_back("So three people?", window("Me and two others."))
        await self.up_to("veg_days")
        await self.assertRefused(
            "number_not_heard",
            self.desk.answer(number("veg_days", 3, "yes"), window("Yes, I love fruit.")),
            {"step_id": "veg_days", "reason": "number_not_heard"})

    async def test_an_unclear_turn_does_not_forget_what_was_said_back(self):
        await self.agreed()
        self.desk.said_back("So five people, counting you?", window(FAMILY))
        reply = await self.desk.unclear(window(FAMILY), cause="silence")
        self.assertTrue(reply.same_question)
        reply = await self.desk.answer(number("household_size", 5, "my wife and three kids"),
                                       window(FAMILY, "Yes, that's right."))
        self.assertTrue(reply.ok)

    async def test_a_conflict_ends_when_the_caller_confirms(self):
        await self.agreed()
        await self.up_to("main_shop")
        text = "The market, I mean the one with a big parking lot and trolleys."
        chosen = option("main_shop", "supermarket", "the one with a big parking lot")
        await self.assertRefused("conflict", self.desk.answer(chosen, window(text)),
                                 {"step_id": "main_shop", "reason": "conflict"})
        reply = await self.desk.answer(chosen, window(text, "Yes, exactly, a supermarket."))
        self.assertTrue(reply.ok, reply)

    async def test_usual_answers_without_a_number(self):
        await self.agreed()
        await self.up_to("veg_days")
        reply = await self.desk.answer(number("veg_days", 7, "every day"), window("Every day!"))
        self.assertEqual((reply.recorded.number, reply.recorded.unit, reply.recorded.flags),
                         (7.0, "days", ()))

    async def test_an_estimate_and_an_implausible_amount_are_flagged(self):
        await self.agreed()
        await self.up_to("food_spend_week")
        reply = await self.desk.answer(
            number("food_spend_week", 2000, "about two thousand"), window("About two thousand."))
        self.assertEqual(set(reply.recorded.flags), {"approximate", "hors_plage_plausible"})

    async def test_not_answering_is_an_answer(self):
        await self.agreed()
        for kind, label, text in (("dont_know", "doesn't know", "I don't know."),
                                  ("refused", "prefers not to answer", "I'd rather not say.")):
            question = await self.desk.question()
            reply = await self.desk.answer(Proposal(question.step_id, kind, quote=text),
                                           window(text))
            self.assertEqual((reply.recorded.kind, reply.recorded.label), (kind, label))
        self.assertEqual([t.code for t in self.turns()], ["__dk__", "__ref__"])

    async def test_an_open_answer_is_kept_in_the_caller_s_words(self):
        await self.agreed()
        await self.up_to("hardest_food")
        heard = window("Hold on a second.", "Well, eggs and butter, by far.")
        reply = await self.desk.answer(words("hardest_food", "eggs and butter"), heard)
        self.assertEqual((reply.finished, reply.question), (True, None))
        self.assertEqual(reply.closing_text, Q.prompt("thanks", "en"))
        self.assertEqual(self.turns("hardest_food")[0].raw_text, "Well, eggs and butter, by far.")
        self.assertEqual(await self.desk.disposition(), "complete")

    async def test_a_french_answer_that_begins_with_c_est(self):
        # The old redaction took "c'est le riz" for "it is [NAME]".
        await self.agreed("fr")
        steps = {
            "household_size": (number("household_size", 4, "quatre"), "On est quatre."),
            "main_shop": (option("main_shop", "market", "au marché"), "Au marché."),
            "food_spend_week": (number("food_spend_week", 80, "quatre-vingts"), "Quatre-vingts."),
            "price_change": (option("price_change", "more", "plus cher"), "C'est plus cher."),
            "ate_less": (option("ate_less", "no", "non"), "Non."),
            "veg_days": (number("veg_days", 7, "tous les jours"), "Tous les jours."),
        }
        while (question := await self.desk.question()).step_id != "hardest_food":
            proposal, text = steps[question.step_id]
            self.assertTrue((await self.desk.answer(proposal, window(text, lang="fr"))).ok)
        self.events.clear()
        await self.desk.answer(words("hardest_food", "c'est le riz"),
                               window("C'est le riz.", lang="fr"))
        self.assertEqual(self.turns("hardest_food")[0].raw_text, "C'est le riz.")
        self.assertEqual(self.events[0][1]["label"], "C'est le riz.")

    async def test_personal_details_are_neither_stored_nor_shown(self):
        await self.agreed()
        await self.up_to("hardest_food")
        await self.desk.answer(words("hardest_food", "beef"), window(
            "Beef. My name is Awa Diallo, call me at 212 555 0123."))
        seen = str(self.rows()) + str(self.events)
        self.assertIn("Beef", seen)
        for detail in ("Awa", "Diallo", "555", "0123"):
            self.assertNotIn(detail, seen)

    async def test_private_words_stay_off_the_page(self):
        await self.agreed(public_words=False)
        await self.up_to("hardest_food")
        await self.desk.answer(words("hardest_food", "eggs"), window("Eggs."))
        await self.desk.correct(words("hardest_food", "butter"), window("No, butter."))
        await self.desk.correct(option("main_shop", "market", "the market"),
                                window("And the market, actually."))
        recorded, corrected, shop = (data for _, data in self.events)
        self.assertEqual((recorded["label"], corrected["old_label"], corrected["new_label"]),
                         ("", "", ""))
        self.assertEqual((shop["old_label"], shop["new_label"]), ("supermarket", "open-air market"))
        self.assertEqual(self.turns("hardest_food")[-1].raw_text, "butter")    # still stored

    async def test_two_answers_at_once_are_taken_one_after_the_other(self):
        await self.agreed()
        proposal, text = PLAIN["household_size"]
        replies = await asyncio.gather(*(self.desk.answer(proposal, window(text))
                                         for _ in range(3)))
        self.assertEqual([r.ok for r in replies], [True, False, False])
        self.assertEqual([r.reason for r in replies[1:]], ["not_current"] * 2)
        self.assertEqual(len(self.turns()), 1)

    async def test_two_calls_do_not_mix(self):
        first, second = await self.agreed(caller="r_one"), await self.agreed(caller="r_two")
        await asyncio.gather(
            first.answer(number("household_size", 2, "two"), window("Two.")),
            second.answer(number("household_size", 6, "six"), window("Six.")))
        self.assertEqual([a.number for a in await first.answers()], [2.0])
        self.assertEqual([a.number for a in await second.answers()], [6.0])


class TestDeskKeypad(DeskCase):
    async def test_a_whole_interview_with_the_keys(self):
        await self.agreed()
        for digits in ("4", "1", "120", "3", "1", "2", "0"):
            reply = await self.desk.keypad(digits, window())
            self.assertTrue(reply.ok, reply)
        self.assertEqual([(a.step_id, a.label) for a in await self.desk.answers()], [
            ("household_size", "4"), ("main_shop", "supermarket"), ("food_spend_week", "120"),
            ("price_change", "less"), ("ate_less", "yes"), ("cut_first", "fruit and vegetables"),
            ("veg_days", "0")])
        self.assertEqual({(t.method, t.confidence, t.raw_text) for t in self.turns()},
                         {("dtmf", 1.0, "")})
        self.assertEqual({data["path"] for _, data in self.events}, {"keypad"})

        await self.assertRefused("need_text", self.desk.keypad("1", window()))
        await self.desk.answer(words("hardest_food", "eggs"), window("Eggs."))
        await self.assertRefused("not_current", self.desk.keypad("1", window()))

    async def test_wrong_keys(self):
        await self.agreed()
        await self.assertRefused("out_of_range", self.desk.keypad("99", window()),
                                 {"step_id": "household_size", "reason": "out_of_range"})
        await self.assertRefused("need_text", self.desk.keypad("*", window()))
        await self.up_to("main_shop")
        for digits in ("9", "0", "12"):
            reply = await self.assertRefused("unknown_code", self.desk.keypad(digits, window()))
            self.assertEqual(reply.question.step_id, "main_shop")

    async def test_keys_need_no_words_even_when_the_question_was_cut(self):
        await self.agreed()
        reply = await self.desk.keypad("4", window("Hold on.", question_fraction=0.1))
        self.assertEqual((reply.recorded.number, reply.recorded.flags), (4.0, ()))


class TestDeskCorrections(DeskCase):
    async def test_a_correction_over_the_next_question(self):
        await self.agreed()
        await self.up_to("main_shop")
        reply = await self.desk.correct(number("household_size", 5, "five, sorry"),
                                        window("Five, sorry.", question_fraction=0.2))
        self.assertTrue(reply.ok and reply.same_question)
        self.assertEqual((reply.previous.number, reply.recorded.number), (4.0, 5.0))
        self.assertEqual(reply.question.step_id, "main_shop")
        self.assertEqual(self.events, [("answer.corrected", {
            "step_id": "household_size", "kind": "number", "code": "__num__", "number": 5.0,
            "label": "5", "unit": None, "method": "voice", "path": "llm",
            "flags": ["correction"], "old_label": "4", "new_label": "5", "reopened": [],
            "dropped": []})])
        old, new = self.turns("household_size")
        self.assertEqual((old.code, old.value_num, old.raw_text),
                         (None, None, "There are four of us."))
        self.assertEqual((new.value_num, new.raw_text), (5.0, "Five, sorry"))

    async def test_a_correction_that_opens_a_question_then_one_that_closes_it(self):
        await self.agreed()
        await self.up_to("veg_days", NO)
        self.assertEqual([t.code for t in self.turns("cut_first")], ["__skipped__"])
        reply = await self.desk.correct(option("ate_less", "yes", "yes we did"),
                                        window("Wait, yes, we did skip some meals."))
        self.assertEqual((reply.reopened, reply.dropped), (("cut_first",), ()))
        self.assertEqual((reply.question.step_id, reply.same_question), ("cut_first", False))
        self.assertEqual(self.events[-1][1]["reopened"], ["cut_first"])
        self.assertTrue((await self.desk.answer(*self.said("cut_first"))).ok)

        reply = await self.desk.correct(option("ate_less", "no", "no we did not"),
                                        window("No, sorry, no we did not."))
        self.assertEqual((reply.reopened, reply.dropped), ((), ("cut_first",)))
        self.assertEqual(reply.question.step_id, "veg_days")
        self.assertNotIn("cut_first", [a.step_id for a in await self.desk.answers()])

    @staticmethod
    def said(step_id):
        proposal, text = PLAIN[step_id]
        return proposal, window(text)

    async def test_a_correction_after_the_last_question(self):
        await self.agreed()
        await self.up_to(None, NO)
        self.assertEqual(await self.desk.disposition(), "complete")
        reply = await self.desk.correct(option("ate_less", "yes", "we did"),
                                        window("Actually we did skip a meal."))
        self.assertEqual((reply.finished, reply.question.step_id), (False, "cut_first"))
        self.assertEqual(await self.desk.disposition(), "in_progress")
        reply = await self.desk.answer(*self.said("cut_first"))
        self.assertEqual((reply.finished, reply.question), (True, None))
        self.assertEqual(await self.desk.disposition(), "complete")

    async def test_a_correction_needs_its_words_too(self):
        await self.agreed()
        await self.up_to("main_shop")
        for reason, proposal, text in (
                ("number_not_heard", number("household_size", 6, "five"), "Five, sorry."),
                ("quote_not_found", number("household_size", 6, "we are six"), "Five, sorry."),
                ("alternatives", number("household_size", 5, "five or six"), "Five or six."),
                ("out_of_range", number("household_size", 30, "thirty"), "Thirty."),
                ("unchanged", number("household_size", 4, "four"), "Four, as I said."),
                ("not_answered", option("price_change", "less", "less"), "Less."),
                ("unknown_step", number("income", 5, "five"), "Five.")):
            with self.subTest(reason=reason):
                await self.assertRefused(reason, self.desk.correct(proposal, window(text)),
                                         {"step_id": proposal.step_id, "reason": reason})
        self.assertEqual([a.number for a in await self.desk.answers()], [4.0])

    async def test_a_correction_can_be_said_back(self):
        await self.agreed()
        await self.up_to("main_shop")
        heard = window("Wait, I forgot the twins.")
        self.desk.said_back("So that makes six people in all?", heard)
        reply = await self.desk.correct(number("household_size", 6, "I forgot the twins"),
                                        window("Wait, I forgot the twins.", "Yes, right."))
        self.assertEqual((reply.recorded.number, set(reply.recorded.flags)),
                         (6.0, {"read_back", "correction"}))


class TestDeskRest(DeskCase):
    async def test_a_question_is_left_after_too_many_unclear_turns(self):
        await self.agreed()
        for cause, method, kept, gave_up in (("silence", "voice", "", False),
                                             ("bad_key", "dtmf", "", False),
                                             ("not_understood", "voice", "Blah blah.", True)):
            with self.subTest(cause=cause):
                reply = await self.desk.unclear(window("Blah blah."), cause=cause)
                self.assertTrue(reply.ok)
                self.assertIs(reply.same_question, not gave_up)
                self.assertEqual(self.events[-1], ("answer.rejected", {
                    "step_id": "household_size", "reason": cause, "gave_up": gave_up}))
                turn = self.turns()[-1]
                self.assertEqual((turn.method, turn.raw_text or ""), (method, kept))
                self.assertIn(cause, turn.flags)
        self.assertEqual((await self.desk.question()).step_id, "main_shop")
        self.assertEqual(await self.desk.answers(), ())

    async def test_unclear_without_an_open_question(self):
        await self.desk.start()
        await self.assertRefused("not_current", self.desk.unclear(window(), cause="silence"))

    async def test_another_language(self):
        await self.agreed()
        await self.up_to("price_change")
        reply = await self.desk.set_language("fr")
        self.assertTrue(reply.ok and reply.same_question)
        self.assertEqual(reply.question.text, Q.step("price_change").prompt("fr"))
        self.assertEqual(self.desk.language, "fr")
        reply = await self.desk.answer(option("price_change", "less", "moins cher"),
                                       window("Moins cher.", lang="fr"))
        self.assertEqual(reply.recorded.label, "moins cher")

    async def test_another_language_before_the_consent(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        reply = await self.desk.set_language("fr")
        self.assertTrue(reply.ok)
        # The text must be heard again in the language of the agreement.
        await self.assertRefused("not_announced", self.desk.record_consent(
            True, window("Oui.", lang="fr"), path="rules"))
        self.assertEqual(self.desk.opening()[-1].text, Q.prompt("consent_survey", "fr"))

    async def test_a_call_that_ends_early(self):
        await self.agreed()
        await self.up_to("ate_less")                           # half of the questions
        await self.desk.close("hangup")
        self.assertEqual(await self.desk.disposition(), "partial")
        self.assertEqual(self.stored().meta["close_reason"], "hangup")
        await self.desk.close("silence")                       # already over: no effect
        self.assertEqual(self.stored().meta["close_reason"], "hangup")

    async def test_a_call_that_ends_before_it_starts(self):
        self.assertTrue((await self.desk.close("hangup")).finished)
        self.assertEqual((await self.desk.disposition(), await self.desk.answers()),
                         ("breakoff", ()))
        self.assertIsNone(await self.desk.question())
        proposal, text = PLAIN["household_size"]
        await self.assertRefused("closed", self.desk.answer(proposal, window(text)),
                                 {"step_id": "household_size", "reason": "closed"})

    async def test_delete_my_answers(self):
        await self.agreed()
        await self.up_to("hardest_food")
        await self.desk.answer(words("hardest_food", "eggs"), window("Mostly eggs and butter."))
        self.events.clear()
        reply = await self.desk.erase()
        self.assertTrue(reply.finished)
        self.assertEqual(self.events, [("call.erased", {})])
        self.assertEqual((await self.desk.answers(), await self.desk.disposition()),
                         ((), "refusal"))
        everything = str(self.rows())
        for left in ("butter", "supermarket", "four of us", "r_caller"):
            self.assertNotIn(left, everything)
        proposal, text = PLAIN["household_size"]
        self.assertFalse((await self.desk.answer(proposal, window(text))).ok)

    async def test_delete_before_anything_was_recorded(self):
        reply = await self.desk.erase()
        self.assertTrue(reply.ok and reply.finished)
        self.assertEqual(self.events, [("call.erased", {})])

    async def test_calls_left_open_by_a_crash_are_closed(self):
        left = await self.agreed(caller="r_one")
        await self.up_to("ate_less")
        done = await self.agreed(caller="r_two")
        await self.up_to(None)
        other = self.engine.start(language="en", stratum="web", channel="web").interview_id
        self.assertEqual(close_orphans(self.store, self.engine), 1)
        self.assertEqual(close_orphans(self.store, self.engine), 0)
        self.assertEqual((await left.disposition(), await done.disposition()),
                         ("partial", "complete"))
        self.assertEqual(self.store.get_interview(left.interview_id).meta["close_reason"],
                         "restart")
        self.assertEqual(self.store.get_interview(other).disposition, "in_progress")


# --------------------------------------------------------------------------
# The tools of the model
# --------------------------------------------------------------------------

def call(name, **fields) -> ToolCall:
    return ToolCall("toolu_1", name, fields)


class TestToolInputs(unittest.TestCase):
    def test_the_definitions(self):
        self.assertEqual([t["name"] for t in TOOLS], [
            "record_consent", "record_answer", "correct_answer", "repeat_question",
            "explain_question", "switch_language", "end_interview"])
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                schema = tool["input_schema"]
                self.assertEqual(set(tool), {"name", "description", "eager_input_streaming",
                                             "input_schema"})
                self.assertIs(schema["additionalProperties"], False)
                self.assertLessEqual(set(schema["required"]), set(schema["properties"]))
                if "say" in schema["properties"]:              # what is recorded comes first
                    self.assertEqual(list(schema["properties"])[-1], "say")
                    self.assertNotIn("say", schema["required"])
        json.dumps(TOOLS)

    def test_good_inputs(self):
        for good in (
                call("record_consent", decision="yes", heard="fine by me"),
                call("record_answer", step_id="household_size", answer="4", heard="four"),
                call("record_answer", step_id="food_spend_week", answer="$1,250.50", heard="x"),
                call("record_answer", step_id="main_shop", answer=" Supermarket ", heard="x"),
                call("record_answer", step_id="main_shop", answer="dont_know", heard="x"),
                call("record_answer", step_id="hardest_food", answer="words", heard="x", say=""),
                call("record_answer", step_id="hardest_food", answer="eggs", heard="x", say=None),
                call("correct_answer", step_id="ate_less", answer="no", heard="x"),
                call("repeat_question", form="choices"),
                call("explain_question", step_id="price_change"),
                call("switch_language", language="fr"),
                call("end_interview", reason="erase", heard="delete it")):
            with self.subTest(input=good.input):
                self.assertIsNone(check_input(good, Q))

    def test_bad_inputs_are_explained_in_one_sentence(self):
        for bad, expected in (
                (call("save_answer"), "no tool named save_answer"),
                (ToolCall("t", "record_answer", ["household_size"]), "must be an object"),
                (call("record_answer", step_id="household_size", heard="four"), "answer"),
                (call("record_answer", step_id="household_size", answer=4, heard="four"), "answer"),
                (call("record_answer", step_id="household_size", answer="4", heard=" "), "heard"),
                (call("record_answer", step_id="income", answer="4", heard="four"), "step_id"),
                (call("record_answer", step_id="household_size", answer="four", heard="four"),
                 "a number in digits"),
                (call("record_answer", step_id="household_size", answer="3-4", heard="x"),
                 "a number in digits"),
                (call("record_answer", step_id="main_shop", answer="costco", heard="x"),
                 "supermarket, market, small_shop, other, dont_know or refused"),
                (call("record_answer", step_id="main_shop", answer="market", heard="x", note="y"),
                 "no field named note"),
                (call("record_consent", decision="maybe", heard="x"), "one of: yes, no"),
                (call("repeat_question", form="slowly"), "one of: full, choices"),
                (call("switch_language", language="es"), "one of: en, fr"),
                (call("end_interview", reason="stop"), "heard")):
            with self.subTest(input=bad.input):
                problem = check_input(bad, Q)
                self.assertIn(expected, problem)
                self.assertRegex(problem, r"^[A-Zr].*\.$")

    def test_from_a_call_to_a_proposal(self):
        for step_id, answer, expected in (
                ("household_size", "4", number("household_size", 4, "so")),
                ("food_spend_week", "$1,250.50", number("food_spend_week", 1250.5, "so")),
                ("main_shop", "MARKET", option("main_shop", "market", "so")),
                ("hardest_food", "words", words("hardest_food", "so")),
                ("hardest_food", "it is eggs", words("hardest_food", "so")),
                ("veg_days", "dont_know", Proposal("veg_days", "dont_know", quote="so")),
                ("veg_days", "refused", Proposal("veg_days", "refused", quote="so"))):
            with self.subTest(step=step_id, answer=answer):
                request = call("record_answer", step_id=step_id, answer=answer, heard=" so ")
                self.assertEqual(to_proposal(request, Q), expected)

    def test_option_codes_in_capitals(self):
        # Those of the price surveys of this project: "ADAMAOUA", "PHNOM_PENH".
        shop = Q.step("main_shop")
        survey = replace(Q, steps=[replace(shop, options=[
            replace(o, code=o.code.upper()) for o in shop.options])])
        for answer in ("SMALL_SHOP", "small_shop", " Small_Shop "):
            with self.subTest(answer=answer):
                request = call("record_answer", step_id="main_shop", answer=answer, heard="so")
                self.assertIsNone(check_input(request, survey))
                self.assertEqual(to_proposal(request, survey),
                                 option("main_shop", "SMALL_SHOP", "so"))

    def test_the_acknowledgement_written_by_the_model(self):
        four = AnswerView("household_size", "number", "__num__", 4.0, "4", None, "voice")
        shop = AnswerView("main_shop", "option", "market", None, "market", None, "voice")
        for text, recorded, expected in (
                ("Four people, noted", four, "Four people, noted."),
                ("That sounds hard. Thank you for telling me.", shop,
                 "That sounds hard. Thank you for telling me."),
                ("A hard one, I know.", shop, "A hard one, I know."),
                ("**Got it**, thanks!", shop, "Got it, thanks!"),      # no star is read aloud
                ("Five people, noted.", four, ""),                     # not what was recorded
                ("Four people. Is that right?", four, ""),
                ("Two dollars", shop, ""),
                (" ".join(["very"] * (MAX_SAY_WORDS + 1)), shop, ""),
                ("...", shop, ""), ("", shop, ""), (None, shop, ""), (12, shop, "")):
            with self.subTest(text=text):
                self.assertEqual(safe_say(text, recorded, "en"), expected)
        self.assertEqual(safe_say("Quatre personnes, c'est noté", four, "fr"),
                         "Quatre personnes, c'est noté.")
        self.assertEqual(safe_say("Cinq, c'est noté", four, "fr"), "")


SETTINGS = VoiceSettings(public_url="https://voice.example", account_sid="AC" + "0" * 32,
                         auth_token="test")


class TestToolRunner(DeskCase):
    async def agreed(self, language="en", **more):
        await super().agreed(language, **more)
        self.tools = ToolRunner(self.desk, Q, SETTINGS)
        return self.desk

    async def before_consent(self):
        await self.desk.start()
        await self.desk.announcement_heard()
        self.tools = ToolRunner(self.desk, Q, SETTINGS)

    async def run_tool(self, name, said, /, *, phase="interview", spoke=False, **fields):
        """`said`: the caller's words, or the whole window. `fields`: the input of the tool."""
        said = window(said) if isinstance(said, str) else said
        return await self.tools.run(ToolCall("toolu_1", name, fields), said, phase=phase,
                                    already_spoke=spoke)

    @staticmethod
    def spoken(outcome):
        return [(item.kind, item.text) for item in outcome.speech]

    # -- answers --

    async def test_an_accepted_answer_is_followed_by_the_next_question(self):
        await self.agreed()
        outcome = await self.run_tool("record_answer", "There are four of us.",
                                      step_id="household_size", answer="4", heard="four")
        self.assertEqual(outcome.result,
                         "Recorded: household_size = 4. The app then asked main_shop.")
        self.assertEqual(self.spoken(outcome), [
            ("ack", script.phrase("ack_3", "en")), ("question", Q.step("main_shop").prompt("en"))])
        self.assertEqual((outcome.is_error, outcome.needs_model, outcome.window, outcome.close),
                         (False, False, None, None))

    async def test_the_acknowledgement_of_the_model_is_spoken_when_it_is_safe(self):
        await self.agreed()
        await self.up_to("ate_less")
        outcome = await self.run_tool("record_answer", "Yes, my mother.", step_id="ate_less",
                                      answer="yes", heard="yes", say="Thank you for telling me")
        self.assertEqual(outcome.speech[0].text, "Thank you for telling me.")
        outcome = await self.run_tool("record_answer", "Meat.", step_id="cut_first",
                                      answer="meat_fish", heard="meat", say="Meat, really?")
        self.assertIn(outcome.speech[0].text,
                      {script.phrase(f"ack_{n}", "en") for n in (1, 2, 3)})

    async def test_nothing_is_acknowledged_twice(self):
        await self.agreed()
        outcome = await self.run_tool("record_answer", "Four.", step_id="household_size",
                                      answer="4", heard="four", say="Four, noted.", spoke=True)
        self.assertEqual([kind for kind, _ in self.spoken(outcome)], ["question"])

    async def test_the_model_never_supplies_the_stored_text(self):
        await self.agreed()
        await self.up_to("hardest_food")
        outcome = await self.run_tool(
            "record_answer", "Honestly, eggs.", step_id="hardest_food",
            answer="The caller struggles to buy protein", heard="eggs")
        self.assertIn("hardest_food = the caller's words", outcome.result)
        self.assertEqual(self.turns("hardest_food")[0].raw_text, "Honestly, eggs.")
        self.assertNotIn("protein", str(self.rows()) + str(self.events))

    async def test_a_refusal_tells_the_model_what_to_do(self):
        await self.agreed()
        await self.up_to("main_shop")
        for fields, text, expected in (
                ({"step_id": "main_shop", "answer": "market", "heard": "supermarket"},
                 "The supermarket.", "point to supermarket, not market"),
                ({"step_id": "main_shop", "answer": "market", "heard": "in the open air"},
                 "The supermarket.", "Copy them exactly"),
                ({"step_id": "household_size", "answer": "5", "heard": "five"},
                 "Five, sorry.", "use correct_answer"),
                ({"step_id": "main_shop", "answer": "wegmans", "heard": "Wegmans"},
                 "Wegmans.", "supermarket, market, small_shop, other")):
            with self.subTest(expected=expected):
                before = self.rows()
                outcome = await self.run_tool("record_answer", text, **fields)
                self.assertIn(expected, outcome.result)
                self.assertEqual((outcome.is_error, outcome.needs_model, outcome.speech),
                                 (True, True, ()))
                self.assertEqual(outcome.window, window(text), "the words are kept")
                self.assertEqual(self.rows(), before)

    async def test_a_choice_that_was_not_named_is_read_back(self):
        """The model reads "At Wegmans" as a supermarket. The caller has the last word."""
        await self.agreed()
        await self.up_to("main_shop")
        before = self.rows()
        said = window("At Wegmans.", step_id="main_shop")
        outcome = await self.run_tool("record_answer", said, step_id="main_shop",
                                      answer="supermarket", heard="Wegmans", say="Got it.")
        self.assertEqual(self.spoken(outcome),
                         [("notice", "So I'll note: supermarket. Is that right?")])
        self.assertEqual((outcome.asks, outcome.needs_model, outcome.is_error, outcome.close),
                         (True, False, False, None))
        self.assertIn("Not recorded yet", outcome.result)
        self.assertEqual(outcome.window, replace(said, probes=1), "the words are kept")
        self.assertEqual(self.rows(), before)

        yes = window("At Wegmans.", "Yes, that's right.", step_id="main_shop", probes=1)
        done = await self.tools.confirm(outcome.to_confirm, yes)
        self.assertEqual(done.result, "Recorded: main_shop = supermarket. The app then asked "
                                      "food_spend_week.")
        self.assertEqual(done.speech[-1].text, Q.step("food_spend_week").prompt("en"))
        turn = self.turns("main_shop")[0]
        self.assertEqual((turn.code, turn.raw_text, turn.flags),
                         ("supermarket", "At Wegmans. / Yes, that's right.",
                          ["read_back", "interpreted"]))
        kind, data = self.events[-1]
        self.assertEqual((kind, data["path"]), ("answer.recorded", "rules"))

    async def test_a_value_read_back_is_not_recorded_without_the_yes(self):
        await self.agreed()
        await self.up_to("main_shop")
        outcome = await self.run_tool("record_answer", "Can you hear me now?", step_id="main_shop",
                                      answer="supermarket", heard="Can you hear me now")
        for reply in ("No.", "What?", "No, the market."):
            with self.subTest(reply=reply):
                heard = window("Can you hear me now?", reply, step_id="main_shop")
                self.assertIsNone(await self.tools.confirm(outcome.to_confirm, heard))
        self.assertEqual(self.turns("main_shop"), [])

    async def test_a_correction_is_read_back_too(self):
        await self.agreed()
        await self.up_to("food_spend_week")
        outcome = await self.run_tool("correct_answer", "Actually, at Wegmans.",
                                      step_id="main_shop", answer="small_shop", heard="at Wegmans")
        self.assertEqual(self.spoken(outcome), [
            ("notice", "So I'll note: small neighborhood shop. Is that right?")])
        self.assertTrue(outcome.to_confirm.correction)
        done = await self.tools.confirm(outcome.to_confirm,
                                        window("Actually, at Wegmans.", "Yes, exactly."))
        self.assertIn("Changed main_shop from supermarket to small_shop.", done.result)
        self.assertEqual([k for k, _ in self.events][-1], "answer.corrected")
        self.assertEqual(self.events[-1][1]["path"], "rules")

    async def test_a_yes_or_no_that_was_not_said_is_asked_again(self):
        """ "So I'll note: no. Is that right?" "No." Nobody can tell what that means."""
        await self.agreed()
        await self.up_to("ate_less")
        outcome = await self.run_tool("record_answer", "We always have plenty to eat.",
                                      step_id="ate_less", answer="yes", heard="plenty to eat")
        question = Q.step("ate_less").prompt_court("en")
        self.assertEqual(self.spoken(outcome),
                         [("question", f"{question} {script.phrase('choices_yes_no', 'en')}")])
        self.assertEqual((outcome.asks, outcome.to_confirm, outcome.needs_model),
                         (False, None, False))
        self.assertEqual(self.turns("ate_less"), [])
        # For an earlier question there is nothing to repeat: the model asks.
        await self.up_to("veg_days")
        outcome = await self.run_tool("correct_answer", "We managed.", step_id="ate_less",
                                      answer="no", heard="We managed")
        self.assertEqual((outcome.needs_model, outcome.speech, outcome.is_error), (True, (), True))
        self.assertIn("did not name no", outcome.result)

    async def test_an_answer_given_too_early(self):
        await self.agreed()
        heard = window("Four.", question_fraction=0.2)
        outcome = await self.run_tool("record_answer", heard, step_id="household_size",
                                      answer="4", heard="four")
        self.assertEqual(outcome.result, "Not recorded: the caller had heard less than half of the "
                                         "question. The app finished it.")
        self.assertEqual(self.spoken(outcome), [
            ("notice", script.phrase("let_me_finish", "en")),
            ("question", Q.step("household_size").prompt("en"))])
        self.assertEqual((outcome.needs_model, outcome.window, self.turns()), (False, heard, []))

    async def test_the_last_answer(self):
        await self.agreed()
        await self.up_to("hardest_food")
        last = {"step_id": "hardest_food", "answer": "words", "heard": "eggs"}
        outcome = await self.run_tool("record_answer", "Eggs.", **last)
        self.assertIn("asked whether they want to change one", outcome.result)
        self.assertEqual((outcome.speech[-1].text, outcome.close),
                         (script.phrase("anything_to_change", "en"), None))

        # Short of time: no final review.
        await self.agreed()
        self.tools.wrap_up = False
        await self.up_to("hardest_food")
        outcome = await self.run_tool("record_answer", "Eggs.", **last)
        self.assertEqual((outcome.speech[-1].kind, outcome.speech[-1].text, outcome.close),
                         ("closing", Q.prompt("thanks", "en"), "completed"))
        self.assertFalse(outcome.speech[-1].interruptible)

    # -- corrections --

    async def test_five_sorry(self):
        await self.agreed()
        await self.up_to("main_shop")
        outcome = await self.run_tool(
            "correct_answer", window("Five, sorry.", question_fraction=0.3),
            step_id="household_size", answer="5", heard="five, sorry", say="Five people, noted.")
        self.assertEqual(outcome.result, "Changed household_size from 4 to 5. The app then asked "
                                         "main_shop again.")
        self.assertEqual(self.spoken(outcome), [
            ("ack", "Five people, noted."), ("question", Q.step("main_shop").prompt("en"))])
        self.assertEqual((outcome.needs_model, outcome.window.utterances), (False, ()))

    async def test_five_sorry_and_the_next_answer_in_one_breath(self):
        await self.agreed()
        await self.up_to("main_shop")
        outcome = await self.run_tool(
            "correct_answer", "Five, sorry. And at the supermarket.", step_id="household_size",
            answer="5", heard="five, sorry")
        self.assertIn("main_shop is still open, and the caller may have just answered it",
                      outcome.result)
        self.assertEqual([kind for kind, _ in self.spoken(outcome)], ["ack"])   # not asked again
        self.assertTrue(outcome.needs_model and not outcome.is_error)
        self.assertEqual(outcome.window.text(), "And at the supermarket.")
        outcome = await self.run_tool("record_answer", outcome.window, step_id="main_shop",
                                      answer="supermarket", heard="at the supermarket")
        self.assertIn("Recorded: main_shop = supermarket", outcome.result)
        self.assertEqual([a.label for a in await self.desk.answers()], ["5", "supermarket"])

    async def test_a_correction_that_changes_the_questions(self):
        await self.agreed()
        await self.up_to("veg_days", NO)
        outcome = await self.run_tool("correct_answer", "Oh wait, yes, we did.",
                                      step_id="ate_less", answer="yes", heard="yes we did")
        self.assertEqual(outcome.result, "Changed ate_less from no to yes. Must now be asked: "
                                         "cut_first. The app then asked cut_first.")
        self.assertEqual(outcome.speech[-1].text, Q.step("cut_first").prompt("en"))
        outcome = await self.run_tool("correct_answer", "No, sorry, we didn't.",
                                      step_id="ate_less", answer="no", heard="we didn't")
        self.assertIn("No longer applies", (await self._drop_after_answer()).result)

    async def _drop_after_answer(self):
        """cut_first answered, then dropped by a correction."""
        await self.agreed()
        await self.up_to("veg_days")
        return await self.run_tool("correct_answer", "Sorry, no, we didn't.", step_id="ate_less",
                                   answer="no", heard="no we didn't")

    async def test_nothing_to_correct(self):
        await self.agreed()
        await self.up_to("main_shop")
        outcome = await self.run_tool("correct_answer", "Four, as I said.",
                                      step_id="household_size", answer="4", heard="four")
        self.assertIn("Nothing changed", outcome.result)
        self.assertEqual(self.spoken(outcome), [
            ("notice", script.phrase("already_noted", "en")),
            ("question", Q.step("main_shop").prompt_court("en"))])
        self.assertFalse(outcome.needs_model)

    async def test_a_correction_during_the_final_review(self):
        await self.agreed()
        await self.up_to(None)
        outcome = await self.run_tool("correct_answer", "The market, actually.", phase="wrap_up",
                                      step_id="main_shop", answer="market", heard="the market")
        self.assertEqual(outcome.speech[-1].text, script.phrase("anything_else", "en"))
        outcome = await self.run_tool("record_answer", "The market.", phase="wrap_up",
                                      step_id="main_shop", answer="market", heard="the market")
        self.assertIn("use correct_answer", outcome.result)

    # -- consent --

    async def test_consent(self):
        await self.before_consent()
        outcome = await self.run_tool("record_consent", "I don't agree.", phase="consent",
                                      decision="yes", heard="agree")
        self.assertIn("not a clear answer", outcome.result)
        self.assertEqual(self.spoken(outcome), [("notice", script.phrase("consent_again", "en"))])
        self.assertFalse(outcome.needs_model)
        outcome = await self.run_tool("record_consent", "Fire away.", phase="consent",
                                      decision="yes", heard="fire away", say="Great, thanks.")
        self.assertEqual(outcome.result, "The caller agreed to take part. The app then asked "
                                         "household_size.")
        self.assertEqual(self.spoken(outcome), [
            ("ack", "Great, thanks."), ("question", Q.step("household_size").prompt("en"))])

    async def test_a_refusal(self):
        await self.before_consent()
        outcome = await self.run_tool("record_consent", "I'd rather watch the game.",
                                      phase="consent", decision="no", heard="rather watch the game")
        self.assertEqual((outcome.close, outcome.result),
                         ("refused", "The caller declined. The app said goodbye."))
        self.assertEqual(self.spoken(outcome), [("closing", Q.prompt("refusal_ack", "en"))])
        self.assertNotIn("game", str(self.rows()))

    async def test_consent_before_the_whole_text_was_heard(self):
        await self.desk.start()
        self.tools = ToolRunner(self.desk, Q, SETTINGS)
        outcome = await self.run_tool("record_consent", "Fire away.", phase="consent",
                                      decision="yes", heard="fire away")
        self.assertEqual(outcome.speech, self.desk.opening())
        self.assertEqual(self.stored().consent_survey, "pending")

    async def test_an_answer_before_consent(self):
        await self.before_consent()
        outcome = await self.run_tool("record_answer", "Four.", phase="consent",
                                      step_id="household_size", answer="4", heard="four")
        self.assertIn("Ask for their agreement first.", outcome.result)
        self.assertEqual((outcome.is_error, self.turns()), (True, []))

    # -- the other tools --

    async def test_repeat(self):
        await self.agreed()
        await self.up_to("main_shop")
        outcome = await self.run_tool("repeat_question", window("Pardon?", probes=1), form="full")
        self.assertEqual(self.spoken(outcome), [("question", Q.step("main_shop").prompt("en"))])
        self.assertEqual(outcome.window.probes, 2)
        outcome = await self.run_tool("repeat_question", "Like what?", form="choices")
        self.assertTrue(outcome.speech[0].text.endswith(
            "The choices are: supermarket, open-air market, small neighborhood shop, or somewhere "
            "else."), outcome.speech[0].text)

    async def test_repeat_outside_the_questions(self):
        await self.before_consent()
        outcome = await self.run_tool("repeat_question", "Pardon?", phase="consent", form="full")
        self.assertEqual(outcome.speech[0].text, Q.prompt("consent_survey", "en"))
        outcome = await self.run_tool("repeat_question", "Like what?", phase="consent",
                                      form="choices")
        self.assertEqual(outcome.speech[0].text, script.phrase("consent_how", "en"))
        await self.agreed()
        await self.up_to(None)
        outcome = await self.run_tool("repeat_question", "Pardon?", phase="wrap_up", form="full")
        self.assertEqual(outcome.speech[0].text, script.phrase("anything_to_change", "en"))

    async def test_why(self):
        await self.agreed()
        for lang in ("en", "fr"):
            if lang == "fr":
                await self.desk.set_language("fr")
            outcome = await self.run_tool("explain_question", "Why?", step_id="household_size")
            step = Q.step("household_size")
            self.assertEqual(self.spoken(outcome), [
                ("why", step.why_for(lang)), ("question", step.prompt_court(lang))])
            self.assertEqual(outcome.window.probes, 1)

    async def test_another_language(self):
        await self.agreed()
        outcome = await self.run_tool("switch_language", "In French, please.", language="fr")
        self.assertEqual((outcome.language, self.desk.language), ("fr", "fr"))
        self.assertEqual(self.spoken(outcome), [
            ("notice", script.phrase("language_switched", "fr")),
            ("question", Q.step("household_size").prompt("fr"))])
        outcome = await self.run_tool("switch_language", "En français.", language="fr")
        self.assertEqual((outcome.is_error, outcome.language), (True, None))

    async def test_another_language_before_the_consent(self):
        await self.before_consent()
        outcome = await self.run_tool("switch_language", "In French, please.", phase="consent",
                                      language="fr")
        self.assertEqual(outcome.speech, self.desk.opening())
        self.assertEqual(outcome.speech[0].text, Q.prompt("announce", "fr"))

    async def test_the_end(self):
        await self.agreed()
        await self.up_to("main_shop")
        outcome = await self.run_tool("end_interview", "What time is it?", reason="erase",
                                      heard="delete everything")
        self.assertTrue(outcome.is_error and outcome.close is None)     # they never said it
        self.assertEqual(len(await self.desk.answers()), 1)
        outcome = await self.run_tool("end_interview", "I need to go.", reason="stop",
                                      heard="I need to go")
        self.assertEqual((outcome.close, outcome.speech[0].text),
                         ("stopped", script.phrase("goodbye_stopped", "en")))
        self.assertEqual(self.stored().meta["close_reason"], "stopped")

    async def test_the_end_of_the_final_review_is_a_complete_interview(self):
        await self.agreed()
        await self.up_to(None)
        outcome = await self.run_tool("end_interview", "No, I'm done.", phase="wrap_up",
                                      reason="stop", heard="I'm done")
        self.assertEqual((outcome.close, outcome.speech[0].text),
                         ("completed", Q.prompt("thanks", "en")))
        self.assertEqual(await self.desk.disposition(), "complete")

    async def test_stop_before_the_consent_is_a_refusal(self):
        await self.before_consent()
        outcome = await self.run_tool("end_interview", "I have to go.", phase="consent",
                                      reason="stop", heard="I have to go")
        self.assertEqual((outcome.close, outcome.speech[0].text),
                         ("refused", Q.prompt("refusal_ack", "en")))
        self.assertEqual(await self.desk.disposition(), "refusal")

    async def test_delete(self):
        await self.agreed()
        await self.up_to("price_change")
        outcome = await self.run_tool("end_interview", "Actually, get rid of all that.",
                                      reason="erase", heard="get rid of all that")
        self.assertEqual((outcome.close, outcome.speech[0].text),
                         ("erased", script.phrase("erased", "en")))
        self.assertEqual((await self.desk.answers(), self.events[-1]), ((), ("call.erased", {})))

    async def test_a_bad_input_goes_back_to_the_model(self):
        await self.agreed()
        heard = window("Four.")
        outcome = await self.run_tool("record_answer", heard, step_id="household_size",
                                      heard="four")
        self.assertEqual((outcome.is_error, outcome.needs_model, outcome.window),
                         (True, True, heard))
        self.assertIn("answer", outcome.result)


# --------------------------------------------------------------------------
# The texts of the app
# --------------------------------------------------------------------------

def question(step_id, lang="en") -> OpenQuestion:
    step = Q.step(step_id)
    return OpenQuestion(
        step.id, step.type, step.prompt(lang), step.prompt_court(lang),
        tuple({"code": o.code, "dtmf": o.dtmf, "label": o.label_for(lang)} for o in step.options),
        step.unit, step.min, step.max, 1 + [s.id for s in Q.steps].index(step_id), len(Q.steps))


class TestScript(unittest.TestCase):
    KEYS = """ack_1 ack_2 ack_3 filler other_language_hint early_answer consent_again consent_how
        let_me_finish not_understood out_of_range say_it already_noted still_there
        technical_problem back_to_survey why_generic anything_to_change anything_else which_answer
        language_switched time_almost_over out_of_time goodbye_silence goodbye_stopped erased
        restart line_busy line_closed connection_lost""".split()

    def test_every_text_exists_in_both_languages_and_can_be_spoken(self):
        for key in {*self.KEYS, *script._PHRASES}:
            texts = script._PHRASES[key]
            with self.subTest(key=key):
                self.assertEqual(set(texts), {"en", "fr"})
                self.assertEqual(*(set(re.findall(r"\{\w+\}", t)) for t in texts.values()))
                for text in texts.values():
                    # Digits, symbols and markup are read badly, or read aloud.
                    self.assertNotRegex(re.sub(r"\{\w+\}", "", text), r"[\d*#$%<>\[\]_/]")
        with self.assertRaises(KeyError):
            script.phrase("no_such_text", "en")

    def test_the_questions_are_those_of_the_questionnaire(self):
        for step in Q.steps:
            for lang in ("en", "fr"):
                with self.subTest(step=step.id, lang=lang):
                    asked = question(step.id, lang)
                    full = script.question_item(asked, form="full", lang=lang)
                    self.assertEqual((full.kind, full.text, full.step_id, full.interruptible),
                                     ("question", step.prompt(lang), step.id, True))
                    for form in ("short", "choices", "keypad"):
                        text = script.question_item(asked, form=form, lang=lang).text
                        self.assertTrue(text.startswith(step.prompt_court(lang)))
                        self.assertNotRegex(text, r"\d")

    def test_the_keypad_menu(self):
        for step_id, lang, expected in (
                ("main_shop", "en",
                 "Press one for supermarket, two for open-air market, three for small neighborhood "
                 "shop, or four for somewhere else. If you prefer not to answer, press the pound "
                 "key."),
                ("ate_less", "en", "Press one for yes or two for no. If you prefer not to answer, "
                                   "press the pound key."),
                ("ate_less", "fr", "Tapez un pour oui ou deux pour non. Si vous préférez ne pas "
                                   "répondre, tapez dièse."),
                ("food_spend_week", "en",
                 "Type the number on your keypad, then press the pound key. If you prefer not to "
                 "answer, press the pound key alone."),
                ("veg_days", "en", "Press a key from zero to seven. If you prefer not to answer, "
                                   "press the pound key."),
                ("hardest_food", "fr", "Dites votre réponse à voix haute. Si vous préférez ne pas "
                                       "répondre, tapez dièse.")):
            with self.subTest(step=step_id, lang=lang):
                self.assertEqual(script.keypad_menu(question(step_id, lang), lang), expected)

    def test_the_choices(self):
        for step_id, expected in (
                ("ate_less", "You can say yes, no, or skip."),
                ("household_size", "I can take a number from one to twenty."),
                ("food_spend_week", "I can take a number from zero to three thousand."),
                ("hardest_food", "Any food, in your own words.")):
            with self.subTest(step=step_id):
                text = script.question_item(question(step_id), form="choices", lang="en").text
                self.assertTrue(text.endswith(expected), text)

    def after(self, recorded="number", *, open_question="main_shop", **more):
        fields = {"recorded": AnswerView("household_size", recorded, "__num__", 4.0, "4", None,
                                         "voice"),
                  "question": question(open_question) if open_question else None,
                  "closing_text": Q.prompt("thanks", "en")}
        options = {k: more.pop(k) for k in ("lead", "question_fraction", "wrap_up") if k in more}
        reply = DeskReply(True, **{**fields, **more})
        return [i.text for i in script.after(reply, **{"lead": "", "lang": "en", **options})]

    def test_what_follows_an_answer(self):
        acks = {script.phrase(f"ack_{n}", "en") for n in (1, 2, 3)}
        ack, asked = self.after()
        self.assertIn(ack, acks)
        self.assertEqual(asked, Q.step("main_shop").prompt("en"))
        self.assertEqual(self.after(lead="Four, noted.")[0], "Four, noted.")
        self.assertEqual(self.after("refused")[0], script.phrase("ack_skip", "en"))
        self.assertEqual(self.after(recorded="dont_know")[0], script.phrase("ack_skip", "en"))
        # The acknowledgements change along the interview.
        self.assertEqual({self.after(open_question=s.id)[0] for s in Q.steps}, acks)

    def test_the_same_question_again(self):
        full, short = Q.step("main_shop").prompt("en"), Q.step("main_shop").prompt_court("en")
        self.assertEqual(self.after(same_question=True, question_fraction=0.2)[1], full)
        self.assertEqual(self.after(same_question=True, question_fraction=0.9)[1], short)
        self.assertEqual(self.after(same_question=False, question_fraction=0.9)[1], full)

    def test_the_end(self):
        self.assertEqual(self.after(open_question=None)[1],
                         script.phrase("anything_to_change", "en"))
        ack, goodbye = self.after(open_question=None, wrap_up=False)
        self.assertEqual(goodbye, Q.prompt("thanks", "en"))
        self.assertNotIn("Thank you", ack)                     # the goodbye begins with it


# --------------------------------------------------------------------------
# The live results
# --------------------------------------------------------------------------

class TestResults(DeskCase):
    async def interview(self, caller, ref="c_test2345", **changes):
        """A whole interview with some other answers: step_id=(proposal, words)."""
        await self.agreed(caller=caller, ref=ref)
        await self.up_to(None, changes)
        return self.desk

    def read_all(self):
        """The owner of the line has read every open answer."""
        for interview in self.store.interviews():
            interview.meta["words_shown"] = True
            self.store.save_interview(interview)

    async def test_no_call_yet(self):
        results = results_so_far(self.store, Q, public_words=True)
        self.assertEqual(results["calls"], 0)
        self.assertEqual(results["steps"]["household_size"], {"n": 0, "median": None})
        self.assertEqual(results["steps"]["main_shop"], {
            "n": 0, "counts": {"supermarket": 0, "market": 0, "small_shop": 0, "other": 0}})
        self.assertEqual(results["steps"]["hardest_food"], {"n": 0, "recent": [], "waiting": 0})
        self.assertEqual(words_waiting(self.store, Q), [])

    async def test_counts_medians_and_words(self):
        await self.interview("r_one")
        await self.interview(
            "r_two", household_size=(number("household_size", 2, "two"), "Two."),
            main_shop=(option("main_shop", "market", "the market"), "The market."),
            hardest_food=(words("hardest_food", "butter"), "Butter."), **NO)
        await self.interview(
            "r_three", household_size=(number("household_size", 7, "seven"), "Seven."),
            main_shop=(Proposal("main_shop", "dont_know", quote="don't know"), "I don't know."),
            food_spend_week=(Proposal("food_spend_week", "refused", quote="skip"), "Skip."))
        # A correction replaces the first answer: it is not counted twice.
        await self.desk.correct(number("household_size", 3, "three"), window("Three, sorry."))
        self.read_all()
        results = results_so_far(self.store, Q, public_words=True)
        steps = results["steps"]
        self.assertEqual(results["calls"], 3)
        self.assertEqual(steps["household_size"], {"n": 3, "median": 3.0})
        self.assertEqual(steps["main_shop"]["counts"],
                         {"supermarket": 1, "market": 1, "small_shop": 0, "other": 0})
        self.assertEqual((steps["main_shop"]["n"], steps["food_spend_week"]["n"]), (2, 2))
        self.assertEqual(steps["ate_less"]["counts"], {"yes": 2, "no": 1})
        self.assertEqual(steps["cut_first"]["n"], 2)            # not asked in the second call
        self.assertCountEqual(steps["hardest_food"]["recent"], ["Eggs.", "Eggs.", "Butter."])
        json.dumps(results)

        private = results_so_far(self.store, Q, public_words=False)["steps"]["hardest_food"]
        self.assertEqual(private, {"n": 3, "recent": [], "waiting": 0})

    async def test_refused_and_erased_calls_are_not_counted(self):
        kept = await self.interview("r_one")
        self.assertIsNotNone(kept)
        erased = await self.interview("r_two", hardest_food=(
            words("hardest_food", "caviar"), "Caviar."))
        await erased.erase()
        self.desk = self.new_desk(caller="r_three")
        await self.desk.start()
        await self.desk.announcement_heard()
        await self.desk.record_consent(False, window("No."), path="rules")
        other = self.engine.start(language="en", stratum="web", channel="web").interview_id
        self.engine.mark_announced(other)
        self.engine.record_consent(other, granted=True, method="voice")
        self.engine.submit_coded(other, step_id="household_size", value_num=19, raw_text="19")

        self.read_all()
        results = results_so_far(self.store, Q, public_words=True)
        self.assertEqual(results["calls"], 1)
        self.assertEqual(results["steps"]["household_size"], {"n": 1, "median": 4.0})
        self.assertEqual(results["steps"]["hardest_food"]["recent"], ["Eggs."])

    async def test_only_the_last_words_are_shown(self):
        foods = ["beef", "eggs", "milk", "rice", "bread", "coffee", "fish", "butter"]
        for n, food in enumerate(foods):
            with patch("ndara.engine.utcnow", return_value=f"2026-12-28T10:{n:02}:00+00:00"):
                await self.interview(f"r_{n}", hardest_food=(words("hardest_food", food), food))
        self.read_all()
        shown = results_so_far(self.store, Q, public_words=True)["steps"]["hardest_food"]
        self.assertEqual(shown["n"], len(foods))
        self.assertEqual(shown["recent"], foods[::-1][:RECENT_WORDS])

    async def test_words_are_quoted_once_the_owner_has_read_them(self):
        """No mask finds every name, and a caller may speak of someone else."""
        def food():
            return results_so_far(self.store, Q, public_words=True)["steps"]["hardest_food"]

        refs = {}
        for caller, said in (("r_one", "Beef."), ("r_two", "Milk, says my neighbor."),
                             ("r_three", "Rice.")):
            refs[caller] = f"c_{caller}"
            await self.interview(caller, refs[caller], hardest_food=(
                words("hardest_food", said.split(",")[0].strip(".")), said))
        self.assertEqual(food(), {"n": 3, "recent": [], "waiting": 3})
        self.assertEqual([(w["call"], w["step_id"], w["words"])
                          for w in words_waiting(self.store, Q)],
                         [(refs["r_one"], "hardest_food", "Beef."),
                          (refs["r_two"], "hardest_food", "Milk, says my neighbor."),
                          (refs["r_three"], "hardest_food", "Rice.")])

        self.assertTrue(show_words(self.store, refs["r_one"]))
        self.assertEqual(food(), {"n": 3, "recent": ["Beef."], "waiting": 2})
        self.assertTrue(erase_call(self.store, self.engine, refs["r_two"]))
        self.assertTrue(erase_call(self.store, self.engine, refs["r_two"]))    # a second time
        self.assertEqual(food(), {"n": 2, "recent": ["Beef."], "waiting": 1})
        self.assertFalse(show_words(self.store, refs["r_two"]))
        for unknown in ("c_unknown", ""):
            self.assertFalse(show_words(self.store, unknown))
            self.assertFalse(erase_call(self.store, self.engine, unknown))
        erased = next(iv for iv in self.store.interviews()
                      if iv.meta["reference"] == refs["r_two"])
        self.assertEqual((erased.respondent_hash, erased.consent_survey), ("", "withdrawn"))
        self.assertNotIn("neighbor", str([tuple(r) for r in self.store.conn.execute(
            "SELECT * FROM turns")]))

    async def test_personal_data_said_in_an_answer_is_not_even_stored(self):
        """The transcription writes a number in words; the caller was promised that it is never
        shown."""
        said = ("Beef. Call me at four one five, five five five, two six seven one, "
                "I'm John Smith, john dot smith at gmail dot com, 1420 Maple Street.")
        await self.interview("r_one", hardest_food=(words("hardest_food", said), said))
        stored = self.engine.answers(self.desk.interview_id)["hardest_food"].raw_text
        self.assertTrue(stored.startswith("Beef. Call me at [TEL]"), stored)
        for private in ("four one", "Smith", "smith", "gmail", "Maple", "1420"):
            self.assertNotIn(private, stored)


if __name__ == "__main__":
    unittest.main()
