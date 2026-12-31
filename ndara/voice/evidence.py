"""Did the caller say it? (design, section 9)

The model proposes an answer; this module compares the proposal with the transcript before the
engine sees it. Everything here is a pure function of the words, so the same call always gives
the same verdict.

It also holds the few phrases that are understood without the model: a plain yes or no, "stop",
"delete my answers", a plain answer when the model is down.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from ..questionnaire import Step
from .quantities import NumberReading, fold, scan, spoken_numbers
from .types import Heard, Lang, Proposal, Utterance

__all__ = [
    "MIN_QUESTION_HEARD", "MIN_QUOTE_MATCH", "NumberReading", "Verdict", "asks_to_repeat",
    "asks_why", "check_consent", "check_proposal", "confirms", "is_backchannel",
    "is_erase_request", "is_here", "is_hesitation", "is_nothing_to_change", "is_plain_yes",
    "is_small_talk", "is_stop_request", "language_request", "may_answer", "plain_answer",
    "plain_consent", "quote_matches", "quoted_words", "rules_opinion", "said_back", "says_no",
    "spoken_numbers", "without_quote",
]

MIN_QUESTION_HEARD = 0.5
MIN_QUOTE_MATCH = 0.8
QUESTION_CUT_BELOW = 0.95
"""Below this share of the question played, the turn gets the flag `question_cut`."""


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    detail: str = ""
    flags: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# Words
# --------------------------------------------------------------------------

def _norm(text: str) -> str:
    """Lower case, no accents, no punctuation, no hyphen, single spaces."""
    return re.sub(r"[\W_]+", " ", fold(text)).strip()


def _present(text: str, phrase: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None


def _take_out(text: str, phrases: Iterable[str]) -> tuple[list[str], str]:
    """The phrases found in a normalized text, and what is left of it.

    The longest phrases go first and their words are used up: "super market" is found before the
    "market" it contains, and "moins cher" before "cher".
    """
    found = []
    for phrase in sorted({_norm(p) for p in phrases} - {""}, key=lambda p: (-len(p), p)):
        text, count = re.subn(rf"(?<!\w){re.escape(phrase)}(?!\w)", " | ", text)
        if count:
            found.append(phrase)
    return found, " ".join(text.split())


def _only(text: str, phrases: Iterable[str], lang: Lang, *, asides: Iterable[str] = ()) -> bool:
    """True when the text holds at least one of the phrases, and nothing else but fillers."""
    found, rest = _take_out(_norm(text), phrases)
    return bool(found) and not _leftover(rest, (*_FILLERS[lang], *asides))


def _leftover(text: str, allowed: Iterable[str]) -> list[str]:
    _, rest = _take_out(text, allowed)
    return [w for w in rest.split() if w != "|"]


_FILLERS = {
    "en": ("um", "uh", "uhm", "er", "erm", "ah", "oh", "hm", "hmm", "well", "so", "then", "now",
           "please", "thanks", "thank you", "thank you very much", "very much", "hi", "hello",
           "hey", "ndara", "sir", "madam", "ma am", "actually", "just", "really", "you know",
           "let s see", "sorry", "and", "like"),
    "fr": ("euh", "heu", "ah", "oh", "hm", "hmm", "ben", "bah", "bon", "alors", "donc", "eh bien",
           "eh", "bien", "s il vous plait", "s il te plait", "svp", "merci", "merci beaucoup",
           "bonjour", "allo", "ndara", "monsieur", "madame", "en fait", "vraiment", "voila",
           "pardon", "desole", "desolee", "et", "enfin"),
}
_ASIDES = {
    "en": ("ok", "okay", "alright", "all right", "right", "great", "good", "look", "listen",
           "but", "i m sorry", "excuse me"),
    "fr": ("ok", "okay", "d accord", "mais", "ecoutez", "ecoute", "excusez moi", "tres bien"),
}
"""Said before a request that means the same without them: "Okay, that's all"."""

_NEGATION = {
    "en": re.compile(r"(?<!\w)(?:no|nope|nah|not|never|none|nothing|neither|nor|without|cannot|"
                     r"\w+n t)(?!\w)"),
    "fr": re.compile(r"(?<!\w)(?:non|nan|ne|n|pas|jamais|aucune?|rien|ni|sans|nullement)(?!\w)"),
}
_NOT_A_NEGATION = {
    "en": ("not bad", "no problem", "no worries", "no doubt", "no issue", "why not",
           "i don t mind", "i wouldn t mind", "no objection", "no objections"),
    "fr": ("pas mal", "pas de probleme", "pas de souci", "pas de soucis", "sans doute",
           "sans probleme", "sans souci", "pourquoi pas", "n est ce pas", "aucun probleme",
           "aucun souci", "ca ne me derange pas", "ca me derange pas"),
}


def _negated(text: str, lang: Lang) -> bool:
    _, text = _take_out(text, _NOT_A_NEGATION[lang])
    return _NEGATION[lang].search(text) is not None


# --------------------------------------------------------------------------
# The quote
# --------------------------------------------------------------------------

# The transcript may hold "4" where the model writes "four": both sides are compared in words.
_IN_WORDS = {lang: {str(n): word for n, word in enumerate(words.split())} for lang, words in {
    "en": "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
          "fifteen sixteen seventeen eighteen nineteen twenty",
    "fr": "zero un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze "
          "quinze seize",
}.items()}


def _spans(text: str, lang: Lang) -> list[tuple[str, int, int]]:
    """Each word, normalized, with its place in the original text."""
    words = []
    for match in re.finditer(r"[^\W_]+", text or ""):
        word = fold(match.group())
        words.append((_IN_WORDS[lang].get(word, word), match.start(), match.end()))
    return words


def _best_place(quote: Sequence[str], words: Sequence[str]) -> tuple[int, int, int]:
    """Where the quote is in the transcript: number of its words found in order, start, end."""
    best = (0, 0, 0)
    if not quote or not words:
        return best
    missing = len(quote) - math.ceil(MIN_QUOTE_MATCH * len(quote) - 1e-9)
    first = set(quote[:missing + 1])
    reach = len(quote) + max(2, len(quote) // 2)
    for start, word in enumerate(words):
        if word not in first:
            continue
        # Longest common subsequence, one transcript word at a time.
        row = [0] * (len(quote) + 1)
        for end in range(start, min(len(words), start + reach)):
            previous, before = row, row[-1]
            row = [0]
            for i, wanted in enumerate(quote):
                row.append(previous[i] + 1 if wanted == words[end]
                           else max(previous[i + 1], row[i]))
            size = end + 1 - start
            if row[-1] > before and (row[-1] > best[0] or (
                    row[-1] == best[0] and size < best[2] - best[1])):
                best = (row[-1], start, end + 1)
    return best


def quote_matches(quote: str, transcript: str, lang: Lang) -> bool:
    """At least 80 % of the words of the quote are in the transcript, in order and close
    together."""
    wanted = [w for w, _, _ in _spans(quote, lang)]
    found, _, _ = _best_place(wanted, [w for w, _, _ in _spans(transcript, lang)])
    return bool(wanted) and found >= math.ceil(MIN_QUOTE_MATCH * len(wanted) - 1e-9)


def quoted_words(heard: Heard, quote: str, lang: Lang, *, whole: bool = False) -> str:
    """The caller's own words that the quote points to, as they were transcribed. The text that
    is stored never comes from the model. `whole`: the full utterances that hold the quote."""
    wanted = [w for w, _, _ in _spans(quote, lang)]
    places = [(n, start, end, word) for n, u in enumerate(heard.utterances)
              for word, start, end in _spans(u.text, lang)]
    found, first, last = _best_place(wanted, [p[3] for p in places])
    if not found:
        return heard.text()
    (one, start, _, _), (two, _, end, _) = places[first], places[last - 1]
    texts = [u.text for u in heard.utterances[one:two + 1]]
    if whole:
        return " / ".join(texts)
    if one == two:
        return texts[0][start:end]
    return " / ".join([texts[0][start:], *texts[1:-1], texts[-1][:end]])


def without_quote(heard: Heard, quote: str, lang: Lang) -> Heard:
    """The window without the words used for a correction. The rest may still answer the open
    question: "Five, sorry. And at the supermarket." """
    wanted = [w for w, _, _ in _spans(quote, lang)]
    best, place = (0, 0, 0), -1
    for n, utterance in enumerate(heard.utterances):
        found = _best_place(wanted, [w for w, _, _ in _spans(utterance.text, lang)])
        if found[0] > 0 and found[0] >= best[0]:
            best, place = found, n
    if place < 0:
        return heard
    utterance = heard.utterances[place]
    words = _spans(utterance.text, lang)
    rest = utterance.text[:words[best[1]][1]] + " " + utterance.text[words[best[2] - 1][2]:]
    rest = re.sub(r"\s+", " ", re.sub(r"^[\s,;:.!?-]+", "", rest)).strip()
    kept = [replace(utterance, text=rest)] if _norm(rest) else []
    return replace(heard, utterances=(*heard.utterances[:place], *kept,
                                      *heard.utterances[place + 1:]))


# --------------------------------------------------------------------------
# Choices
# --------------------------------------------------------------------------

_WEAK_LABELS = {"other", "autre"}
"""Common words: they are a choice only when the caller says almost nothing else."""


def _labels(step: Step, lang: Lang) -> dict[str, str]:
    """Normalized label -> option code."""
    return {_norm(label): option.code
            for option in step.options for label in option.labels.get(lang, [])}


_RULED_OUT = {
    "en": r"(?:not|t)(?: (?:at|in|to|from|the|a|an|any|much|really|so|that))*",
    "fr": r"pas(?: (?:au|aux|a|en|dans|chez|le|la|les|l|un|une|du|des|vraiment|tellement|si))*",
}
"""What stands just before a label that the caller rules out: "not the supermarket"."""

_REPLY_NO = re.compile(r"(?:^|[.!?/])\s*(?:no|nope|nah|non|nan)\s*[,.;!]", re.IGNORECASE)
""" "No, the market": this no answers what was said before, not the question."""


@dataclass(frozen=True)
class _Said:
    """What a text says about the options of a question."""

    named: frozenset[str]
    ruled_out: frozenset[str]
    rest: str                            # the other words, with "|" where a label was


def _codes_said(step: Step, transcript: str, lang: Lang) -> _Said:
    labels = _labels(step, lang)
    ruled_out = set()
    if step.type != "yes_no":
        transcript = _REPLY_NO.sub(" ", transcript)
    rest = _norm(transcript)
    short = len(rest.split()) <= 4
    found = []
    # Longest first, as in `_take_out`: a label that holds its own "not" is a choice.
    for label in sorted(labels, key=lambda name: (-len(name), name)):
        if step.type != "yes_no":
            rest, count = re.subn(rf"(?<!\w){_RULED_OUT[lang]} {re.escape(label)}(?!\w)", " | ",
                                  rest)
            if count:
                ruled_out.add(labels[label])
        rest, count = re.subn(rf"(?<!\w){re.escape(label)}(?!\w)", " | ", rest)
        if count:
            found.append(label)
    rest = " ".join(rest.split())
    if lang == "fr" and any(_NEGATION[lang].search(label) for label in found):
        # "Ca n'a pas change": this "n" belongs to the label "pas change".
        rest = re.sub(r"(?<!\w)(?:ne|n)(?!\w) ?", "", rest)
    named = {labels[label] for label in found if short or label not in _WEAK_LABELS}
    return _Said(frozenset(named), frozenset(ruled_out - named), rest)


def rules_opinion(step: Step, transcript: str, lang: Lang) -> str | None:
    """The option code, only when exactly one label is present and there is no negation. In "No,
    we didn't", the second negation agrees with the first."""
    said = _codes_said(step, transcript, lang)
    if len(said.named) != 1:
        return None
    code = next(iter(said.named))
    if step.type == "yes_no" and code == "no":
        return code
    return None if _negated(said.rest, lang) else code


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------

def _phrases(step: Step, lang: Lang) -> Mapping[str, float]:
    return (step.number_phrases or {}).get(lang) or {}


def _plain(value: float) -> str:
    return f"{value:g}"


def check_proposal(step: Step, proposal: Proposal, heard: Heard, lang: Lang, *,
                   correction: bool = False, confirmed: bool = False) -> Verdict:
    """Compare a proposed answer with what the caller said.

    `confirmed`: the same value was refused once, said back to the caller, and they agreed (see
    `confirms`). It lifts the checks that exist only to have the value said back: a number that
    was not said, a choice that was not named, words that point to another choice.
    """
    if not heard.utterances:
        return Verdict(False, "nothing_heard",
                       "The caller has not said anything since this question was asked.")
    transcript = heard.text()
    if not quote_matches(proposal.quote, transcript, lang):
        return Verdict(False, "quote_not_found",
                       "The words in `heard` are not in what the caller said. Copy them exactly.")
    if not correction and heard.question_fraction < MIN_QUESTION_HEARD:
        return Verdict(False, "question_not_heard",
                       "The caller had heard less than half of the question.")

    # For a correction, the rest of the window may be about another question.
    about = _sentences_with(proposal.quote, heard, lang) if correction else transcript
    flags: list[str] = []
    if proposal.kind == "number":
        reading = spoken_numbers(about, lang, _phrases(step, lang))
        if not reading.values:
            reading = spoken_numbers(transcript, lang, _phrases(step, lang))
        known = _holds(reading, proposal.number)
        if confirmed:
            if reading.alternatives or not known:
                flags.append("read_back")
        elif reading.alternatives:
            return Verdict(False, "alternatives", "The caller gave a choice of numbers, not one. "
                                                  "Ask which one is closest.")
        elif not known:
            value = "" if proposal.number is None else f" {_plain(proposal.number)}"
            return Verdict(False, "number_not_heard",
                           f"The caller did not say the number{value}. Say it back as a short "
                           "question, and record it only if they agree.")
        if reading.approximate:
            flags.append("approximate")
    elif proposal.kind == "option":
        said, opinion = _codes_said(step, about, lang), rules_opinion(step, about, lang)
        if opinion is not None and opinion != proposal.option:
            against = f"point to {opinion}, not {proposal.option}"
        elif proposal.option in said.ruled_out:
            against = f"rule out {proposal.option}"
        else:
            against = ""
        named = proposal.option in said.named
        if not confirmed:
            if against:
                return Verdict(False, "conflict",
                               f"The caller's words {against}. Ask which one they mean.")
            if not named and step.option_by_code(proposal.option or "") is not None:
                # The code cannot tell a good reading from a wrong one, so the caller does.
                return Verdict(False, "not_named",
                               f"The caller did not name {proposal.option}. Ask them whether that "
                               "is what they mean, and record it only if they agree.")
        elif against or not named:
            flags.append("read_back")
        if not named:
            flags.append("interpreted")
    if not correction:
        if any(u.over_speech for u in heard.utterances):
            flags.append("barge_in")
        if heard.question_fraction < QUESTION_CUT_BELOW:
            flags.append("question_cut")
    return Verdict(True, flags=tuple(flags))


def _holds(reading: NumberReading, number: float | None) -> bool:
    return number is not None and any(math.isclose(v, number, abs_tol=1e-6)
                                      for v in reading.values)


def _gives(step: Step, proposal: Proposal, text: str, lang: Lang) -> bool | None:
    """True when these words give the proposed value, False for another one, None for none."""
    if proposal.kind == "number":
        reading = spoken_numbers(text, lang, _phrases(step, lang))
        if not reading.values:
            return None
        return _holds(reading, proposal.number) and not reading.alternatives
    opinion = rules_opinion(step, text, lang)
    return None if opinion is None else opinion == proposal.option


def said_back(step: Step, proposal: Proposal, question: str, lang: Lang) -> bool:
    """Whether a question of the interviewer holds the proposed value: "So five people?" """
    return _gives(step, proposal, question, lang) is True


def confirms(step: Step, proposal: Proposal, fresh: Iterable[Utterance], lang: Lang) -> bool:
    """Whether the words said since a value was said back agree with it.

    They do unless they hold a no, a question or another value. The last sentence that says one
    or the other decides: "No" then "I don't think so" is a no, "No. Yes, sorry, five" is not.
    A yes comes first in "Yes, me, my wife and three kids", so the three is not another value.
    """
    heard, agrees = False, True
    for text in (s.strip() for u in fresh for s in _SENTENCE.findall(u.text)):
        yes = _after_yes(text, lang)
        if yes is None and not text.endswith("?") and not _leftover(_norm(text), _FILLERS[lang]):
            continue                                   # "um": nothing was said yet
        heard, given = True, _gives(step, proposal, text, lang)
        if step.type == "yes_no":
            yes = None                                 # there, a yes is a value
        if given:
            agrees = True
        elif yes is not None and not says_no(text, lang):
            other = plain_answer(step, yes, lang)      # "yes, six"
            agrees = other is None or (other.kind == proposal.kind and _gives(
                step, proposal, yes, lang) is True)
        elif (given is False or says_no(text, lang) or asks_to_repeat(text, lang)
              or text.endswith("?")):
            agrees = False
    return heard and agrees


def may_answer(step: Step, heard: Heard, lang: Lang) -> bool:
    """Whether the words left after a correction are worth showing to the model again."""
    text = heard.text()
    if not _norm(text):
        return False
    if any(_present(_norm(text), _norm(p)) for p in (*_DONT_KNOW[lang], *_SKIP[lang])):
        return True
    if step.type == "numeric":
        return bool(spoken_numbers(text, lang, _phrases(step, lang)).values)
    if step.type == "open_short":
        return len(_norm(text).split()) >= 4
    return bool(_codes_said(step, text, lang).named)


# --------------------------------------------------------------------------
# Consent
# --------------------------------------------------------------------------

_YES = {
    "en": ("yes", "yeah", "yep", "yup", "ya", "sure", "sure thing", "ok", "okay", "alright",
           "all right", "go ahead", "go on", "of course", "absolutely", "definitely", "certainly",
           "i agree", "agreed", "i do", "i accept", "i consent", "i d love to", "i would love to",
           "happy to", "i m happy to", "sounds good", "sounds great", "that s fine", "fine",
           "that s ok", "that s okay", "why not", "please do", "let s go", "let s do it",
           "let s start", "i m ready", "ready", "no problem", "yes i do", "yes i agree",
           "yes you can", "you can", "you may", "great", "perfect", "of course i do", "i will",
           "i ll do it", "do it", "will do", "can do", "let s do this", "by all means",
           "fine by me", "fine with me", "that works",
           "that works for me", "i don t mind", "no objection", "no objections", "i would",
           "would love to", "love to", "i d like to", "i would like to", "i d like that",
           "gladly", "with pleasure", "count me in", "i m in"),
    "fr": ("oui", "ouais", "ouep", "ok", "okay", "d accord", "je suis d accord", "bien sur",
           "volontiers", "avec plaisir", "allez y", "vas y", "allons y", "on y va", "j accepte",
           "je veux bien", "je participe", "je suis partant", "je suis partante", "entendu",
           "ca marche", "ca me va", "c est bon", "pas de probleme", "pas de souci",
           "sans probleme", "pourquoi pas", "absolument", "tout a fait", "certainement",
           "bien entendu", "parfait", "je suis pret", "je suis prete", "vous pouvez",
           "oui j accepte", "oui je veux bien", "si vous voulez", "mais oui", "bien sur que oui",
           "aucun probleme", "aucun souci", "ca ne me derange pas", "ca me derange pas",
           "on peut commencer", "on peut y aller", "je vous ecoute"),
}
_NO = {
    "en": ("no", "nope", "nah", "no way", "no thanks", "no thank you", "not interested",
           "i m not interested", "not today", "not now", "i do not", "i don t", "i do not agree",
           "i don t agree", "i disagree", "i refuse", "i decline", "i don t want to",
           "i do not want to", "i don t want to take part", "i d rather not", "i would rather not",
           "never", "leave me alone", "don t call me", "no i don t", "absolutely not",
           "definitely not", "certainly not", "of course not", "not really", "not at all",
           "not right now", "not at the moment", "i d prefer not to", "i prefer not to",
           "no i m good", "no i m fine", "no i m okay"),
    "fr": ("non", "nan", "non merci", "pas interesse", "pas interessee", "pas question",
           "je ne suis pas interesse", "je ne suis pas interessee", "ca ne m interesse pas",
           "ca m interesse pas", "je refuse", "je n accepte pas", "je ne veux pas",
           "je veux pas", "je ne suis pas d accord", "je suis pas d accord", "pas d accord",
           "pas maintenant", "pas aujourd hui", "je prefere pas", "je ne prefere pas",
           "je prefere ne pas", "laissez moi tranquille", "jamais", "non je ne veux pas",
           "j accepte pas", "je ne participe pas", "je participe pas", "je ne souhaite pas",
           "absolument pas", "certainement pas", "surement pas", "bien sur que non", "mais non",
           "pas du tout", "pas vraiment"),
}
_WITH_CONSENT = {
    "en": ("to take part", "to participate", "to that", "to this", "with that", "in the survey",
           "in this survey", "in your survey", "it s fine", "it s ok", "it s okay"),
    "fr": ("de participer", "a participer", "pour participer", "participer", "a l enquete",
           "a votre enquete", "a cette enquete"),
}
"""Said with a yes or a no, and neither of them alone: "I agree to take part". "It's okay" can be
a polite no."""


_WEAK_YES = {
    "en": {"you can", "you may", "i will", "i would", "i do", "i d like to", "i would like to",
           "great", "perfect", "ready", "fine", "do it", "go on", "will do", "can do", "ya"},
    "fr": {"vous pouvez", "si vous voulez", "parfait", "entendu", "je vous ecoute"},
}
"""A yes when nothing else is said, but not inside a longer sentence: "You can take me off your
list", "I'm fine, thanks", "I would have to ask my wife"."""
_CLEAR_YES = {
    "en": (*(p for p in _YES["en"] if p not in _WEAK_YES["en"]), "agree", "accept", "consent",
           "willing to", "glad to", "go for it", "up for it", "fire away", "ask away",
           "go right ahead"),
    "fr": (*(p for p in _YES["fr"] if p not in _WEAK_YES["fr"]), "accepte", "participe",
           "veux bien", "partant", "partante", "posez vos questions", "posez moi vos questions",
           "posez les questions"),
}
_NOT_NOW = {
    "en": ("maybe", "perhaps", "later", "another time", "some other time", "next time", "tomorrow",
           "next week", "tonight", "this evening", "call back", "call me back", "call you back",
           "call again", "ask my", "ask him", "ask her", "ask them", "check with", "talk to my",
           "speak to my", "think about", "think it over", "it depends", "take me off", "remove me",
           "wrong number", "busy"),
    "fr": ("peut etre", "plus tard", "une autre fois", "la prochaine fois", "demain", "ce soir",
           "semaine prochaine", "rappelez", "rappeler", "rappelle", "rappellerai", "demander a",
           "demande a", "en parler a", "voir avec", "reflechir", "reflechis", "on verra",
           "je verrai", "ca depend", "retirez moi", "enlevez moi", "faux numero",
           "mauvais numero", "occupe", "occupee"),
}
""" "Okay, maybe later", "sure, but I'd have to ask my wife": the yes in it is not an agreement."""


def is_plain_yes(text: str, lang: Lang) -> bool:
    """ "Yes, that's right", and nothing else: the reply to "Is that right?"."""
    return "?" not in text and _only(text, (*_YES[lang], *_THATS_IT[lang]), lang,
                                     asides=_ASIDES[lang])


def plain_consent(text: str, lang: Lang) -> bool | None:
    """A plain yes or no, and nothing else. None: not plain, ask the model."""
    if "?" in text:
        return None
    # All lists together: "no problem" is found before the "no" it contains.
    found, rest = _take_out(_norm(text), (*_YES[lang], *_NO[lang], *_WITH_CONSENT[lang]))
    if _leftover(rest, _FILLERS[lang]):
        return None
    agrees = {_norm(p) for p in _YES[lang]}
    answers = {phrase in agrees for phrase in found if phrase not in _WITH_CONSENT[lang]}
    return answers.pop() if len(answers) == 1 else None


_SENTENCE = re.compile(r"(?:[^.!?]|(?<=\d)\.(?=\d))+[.!?]*")
_CLAUSE = re.compile(r"[,;:]|(?<!\w)(?:but|mais)(?!\w)", re.IGNORECASE)
_NOT_AN_ANSWER = {
    "en": (*_FILLERS["en"], "what", "pardon", "huh", "who is this", "excuse me", "say again",
           "repeat", "mm", "mhm"),
    "fr": (*_FILLERS["fr"], "quoi", "comment", "hein", "qui est ce", "repetez", "mm", "mhm"),
}


def _around(quote: str, text: str, lang: Lang) -> list[str]:
    """The sentences that hold the quote. For a plain yes, only its clause: in "Yes, but who are
    you?", the question is about something else."""
    sentences = [s for s in _SENTENCE.findall(text) if quote_matches(quote, s, lang)] or [text]
    if plain_consent(quote, lang) is not True:
        return sentences
    return [part for sentence in sentences
            for part in ([p for p in _CLAUSE.split(sentence) if quote_matches(quote, p, lang)]
                         or [sentence])]


def _sentences_with(quote: str, heard: Heard, lang: Lang) -> str:
    """The sentences that hold the quote, or everything when it is spread over several."""
    found = [sentence.strip() for u in heard.utterances for sentence in _SENTENCE.findall(u.text)
             if quote_matches(quote, sentence, lang)]
    return " / ".join(found) or heard.text()


def _said_after(quote: str, heard: Heard, lang: Lang) -> str:
    """The words that follow the quote, normalized."""
    wanted = [w for w, _, _ in _spans(quote, lang)]
    for n in reversed(range(len(heard.utterances))):
        text = heard.utterances[n].text
        if quote_matches(quote, text, lang):
            words = [w for w, _, _ in _spans(text, lang)]
            rest = words[_best_place(wanted, words)[2]:]
            return " ".join([*rest, *(_norm(u.text) for u in heard.utterances[n + 1:])])
    return ""


def _without_lead(text: str, lead: Iterable[str]) -> str:
    """A normalized text without the words it begins with, when they are in `lead`."""
    names = "|".join(re.escape(p) for p in sorted(map(_norm, lead), key=len, reverse=True))
    return re.sub(rf"^(?:(?:{names})(?: |$))+", "", text)


def _begins_with(text: str, phrases: Iterable[str]) -> bool:
    return any(re.match(rf"{re.escape(_norm(p))}(?!\w)", text) for p in phrases)


def check_consent(agreed: bool, quote: str, heard: Heard, lang: Lang) -> Verdict:
    """The model read a yes or a no in unusual words. A yes needs a word that says yes, in a
    sentence that is neither a negation nor a question, and nothing after it that takes it back
    or puts it off; a no may not quote a plain yes. If in doubt, the app asks for a plain yes or
    no."""
    if not heard.utterances:
        return Verdict(False, "nothing_heard", "The caller has not said anything yet.")
    if not quote_matches(quote, heard.text(), lang):
        return Verdict(False, "consent_unclear", "Those words were not found.")
    unclear = Verdict(False, "consent_unclear", "Those words are not a clear yes or no.")
    if not _leftover(_norm(quote), _NOT_AN_ANSWER[lang]):
        return unclear
    if not agreed:
        return unclear if plain_consent(quote, lang) else Verdict(True)
    said = [part for u in heard.utterances if quote_matches(quote, u.text, lang)
            for part in _around(quote, u.text, lang)] or [quote]
    if any(_negated(_norm(part), lang) for part in said):
        return unclear
    if all(_is_question(part, lang) for part in said):
        return unclear
    if not any(plain_consent(part, lang) or _says(part, _CLEAR_YES[lang]) for part in said):
        return unclear                                 # "I guess so" is asked again, politely
    # "Yes. Actually, no."
    after = _without_lead(_said_after(quote, heard, lang), (*_FILLERS[lang], *_ASIDES[lang]))
    if _begins_with(after, _NO[lang]) and not _begins_with(after, _NOT_A_NEGATION[lang]):
        return unclear
    since = max(n for n, u in enumerate(heard.utterances)
                if n == 0 or quote_matches(quote, u.text, lang))
    if any(_says(u.text, _NOT_NOW[lang]) for u in heard.utterances[since:]):
        return unclear
    return Verdict(True)


def _says(text: str, phrases: Iterable[str]) -> bool:
    return any(_present(_norm(text), phrase) for phrase in phrases)


def _is_question(text: str, lang: Lang) -> bool:
    """With or without its question mark, which transcripts often miss."""
    if text.rstrip().endswith("?"):
        return True
    words = _without_lead(_norm(text), (*_FILLERS[lang], *_ASIDES[lang], *_YES[lang]))
    return not plain_consent(text, lang) and _ASKING[lang].search(words) is not None


# --------------------------------------------------------------------------
# Phrases understood without the model
# --------------------------------------------------------------------------

_DONT_KNOW = {
    "en": ("i don t know", "i do not know", "don t know", "dunno", "no idea", "i have no idea",
           "not sure", "i m not sure", "i can t remember", "i don t remember", "can t remember"),
    "fr": ("je ne sais pas", "je sais pas", "sais pas", "aucune idee", "je n ai aucune idee",
           "pas la moindre idee", "je ne me souviens pas", "je ne me rappelle pas",
           "je ne suis pas sur", "je ne suis pas sure"),
}
_SKIP = {
    "en": ("skip", "skip it", "skip this", "skip that", "skip this one", "skip this question",
           "skip the question", "pass", "next", "next question", "i d rather not say",
           "i d rather not answer", "i d rather not", "prefer not to say", "prefer not to answer",
           "i prefer not to say", "i prefer not to answer", "none of your business",
           "i don t want to answer", "i don t want to say", "i won t answer"),
    "fr": ("je passe", "passer", "passez", "on passe", "question suivante", "la suivante",
           "suivante", "je prefere ne pas repondre", "je prefere ne pas dire",
           "je ne veux pas repondre", "je veux pas repondre", "je ne souhaite pas repondre",
           "ca ne vous regarde pas", "passons"),
}
_STOP = {
    "en": ("stop", "stop it", "stop now", "stop here", "stop there", "stop this", "stop talking",
           "stop the call", "stop the survey", "stop the interview", "stop calling me",
           "i want to stop", "i want to stop now", "i would like to stop", "i d like to stop",
           "can we stop", "can i stop", "let s stop", "let s stop here", "let s stop there",
           "end the call", "end this call", "end the survey", "end the interview", "end it",
           "i want to end the call", "i want to end this call", "i d like to end the call",
           "hang up", "i want to hang up", "i m hanging up", "i will hang up",
           "i m going to hang up", "goodbye", "good bye", "bye", "bye bye", "that s enough",
           "that s enough questions",
           "i have to go", "i ve got to go", "i got to go", "i gotta go", "i need to go",
           "i must go", "quit", "i quit", "cancel", "i don t want to continue",
           "i do not want to continue", "i don t want to do this",
           "i don t want to do this anymore", "i don t want to do this any more",
           "leave me alone", "no more questions"),
    "fr": ("stop", "arrete", "arretez", "arretez vous", "arretez tout", "arretons", "arretons la",
           "arretons nous la", "on arrete", "on arrete la", "on s arrete", "on s arrete la",
           "on peut arreter", "je veux arreter", "je voudrais arreter", "je souhaite arreter",
           "j arrete", "je m arrete", "je m arrete la", "je raccroche", "je vais raccrocher",
           "je veux raccrocher", "raccrochez", "au revoir", "ca suffit", "c est assez",
           "je dois y aller", "je dois partir", "je dois vous laisser", "il faut que j y aille",
           "laissez moi tranquille", "je ne veux plus continuer", "je veux plus continuer",
           "je ne veux pas continuer", "je veux pas continuer", "je ne veux plus repondre",
           "je veux plus repondre", "fin de l appel", "terminez l appel", "plus de questions"),
}
_NOTHING_TO_CHANGE = {
    "en": ("no", "nope", "nah", "no thanks", "no thank you", "that s all", "that is all",
           "that s it", "that is it", "nothing", "nothing else", "nothing to change",
           "i m done", "i am done", "we re done", "done", "all good", "it s all good", "i m good",
           "we re good", "i m fine", "i m ok", "i m okay", "it s fine", "that s fine", "fine",
           "it s ok", "it s okay", "that s ok", "that s okay", "it s good", "that s good",
           "looks good", "sounds good", "no problem", "great", "everything is fine",
           "everything is good", "everything is correct", "it s correct", "all correct",
           "that s correct", "finished", "i m finished", "goodbye", "bye", "no changes",
           "no change", "i don t", "i wouldn t", "i don t think so", "not really", "not at all",
           "perfect", "that s everything", "i don t want to change anything",
           "i don t want to change any", "i wouldn t change anything", "i don t need to",
           "don t change anything", "leave it", "leave it as it is", "keep it as it is"),
    "fr": ("non", "nan", "non merci", "c est tout", "c est bon", "ce sera tout", "rien",
           "rien du tout", "rien a changer", "rien d autre", "j ai fini", "c est fini", "fini",
           "termine", "j ai termine", "tout est bon", "c est parfait", "parfait", "tout va bien",
           "ca va", "ca ira", "ca me va", "c est bien", "c est bien comme ca", "tres bien",
           "pas de probleme", "au revoir", "pas du tout", "aucune", "non c est bon",
           "c est correct", "tout est correct", "je ne veux rien changer", "je veux rien changer",
           "je ne change rien", "on ne change rien", "ne changez rien", "laissez comme ca",
           "je ne pense pas", "je ne crois pas"),
}
_BACKCHANNEL = {
    "en": ("ok", "okay", "yeah", "yep", "yes", "right", "alright", "all right", "sure", "i see",
           "got it", "mm", "mmm", "mhm", "mm hmm", "mmhmm", "uh huh", "hm", "hmm", "uh", "um",
           "ah", "oh", "huh", "good", "great", "cool", "fine"),
    "fr": ("ok", "okay", "oui", "ouais", "d accord", "je vois", "bien", "tres bien", "hum", "hm",
           "hmm", "mm", "mmm", "mmh", "mhm", "euh", "heu", "ah", "oh", "voila", "bon", "entendu"),
}
# "Delete my answers" cannot be undone, so the whole sentence must be that request: words that may
# come before it, the verb and what to delete, words that may come after it. "Do you delete my data
# after the call?", "I forget everything" and "delete my last answer" are left to the model.
_ERASE_LEAD = {
    "en": (*_FILLERS["en"], *_ASIDES["en"], "yes", "yeah", "no", "nope", "stop", "wait", "hold on",
           "can you", "could you", "would you", "you can", "you could", "you should", "i want to",
           "i want you to", "i d like to", "i d like you to", "i would like to",
           "i would like you to", "i need you to", "i m asking you to", "go ahead and",
           "i changed my mind", "i ve changed my mind", "i have changed my mind"),
    "fr": (*_FILLERS["fr"], *_ASIDES["fr"], "oui", "non", "stop", "attendez", "pouvez vous",
           "pourriez vous", "vous pouvez", "vous pourriez", "est ce que vous pouvez",
           "est ce que vous pourriez", "peux tu", "tu peux", "je veux", "je voudrais",
           "je souhaite", "j aimerais", "je veux que vous", "je voudrais que vous",
           "je souhaite que vous", "j aimerais que vous", "je vous demande d", "je vous demande de",
           "veuillez", "merci de", "merci d", "il faut", "j ai change d avis"),
}
_MINE = {
    "en": r"(?:(?:all|of|my|our|the|this|these|whole|entire) )*"
          r"(?:answers|responses|data|information|info|recordings?|interview|call|records?|words)|"
          r"everything|it all|all(?: of (?:it|this|that|them))?",
    "fr": r"(?:(?:toute?s?|tous|mes|nos|les|ces|cet|cette|l|la|le|mon|ma) )*"
          r"(?:reponses|donnees|informations?|infos|enregistrements?|entretien|appel|paroles)|"
          r"tout(?: ca| cela)?",
}
_SAID_BEFORE = {
    "en": r"(?: (?:that )?(?:i|we)(?: ve| have)?(?: just)? (?:said|told you|gave(?: you)?|"
          r"given(?: you)?|answered))?",
    "fr": r"(?: (?:ce )?que (?:j ai|je vous ai|nous avons|on a) (?:dite?s?|donnee?s?|repondu|"
          r"raconte))?",
}
_ERASE = {
    "en": re.compile(rf"(?:(?:delete|erase|remove|wipe|destroy) (?:{_MINE['en']})|"
                     rf"forget (?:about )?(?:everything|(?:all )?(?:of )?my (?:answers|data)))"
                     rf"{_SAID_BEFORE['en']}(?!\w)|"
                     rf"i (?:want|need|d like|would like) (?:to have )?(?:{_MINE['en']})"
                     rf"{_SAID_BEFORE['en']} (?:to be )?"
                     rf"(?:deleted|erased|removed|destroyed)(?!\w)"),
    "fr": re.compile(rf"(?:(?:efface[rz]?|effaciez|supprime[rz]?|supprimiez|detruire|detruisez|"
                     rf"retire[rz]|retiriez|enleve[rz]|enleviez) (?:{_MINE['fr']})|"
                     rf"(?:oublie[rz]|oubliiez) (?:tout|(?:toutes )?mes (?:reponses|donnees)))"
                     rf"{_SAID_BEFORE['fr']}(?!\w)|"
                     rf"tout (?:effacer|supprimer|detruire|retirer|enlever|oublier)(?!\w)"),
}
_ERASE_TAIL = {
    "en": (*_FILLERS["en"], "right now", "immediately", "for me", "as well", "too", "about me",
           "from your page", "from the page", "from your website", "from the website",
           "from your site", "from your system", "from your records", "from your database",
           "from the internet", "stop", "hang up", "and goodbye", "goodbye", "bye"),
    "fr": (*_FILLERS["fr"], "maintenant", "tout de suite", "immediatement", "pour moi", "aussi",
           "me concernant", "sur moi", "de votre page", "de la page", "de votre site", "du site",
           "de votre systeme", "de vos fichiers", "d internet", "stop", "arretez", "raccrochez",
           "au revoir"),
}
_LANGUAGE = {
    "en": ("french", "in french", "speak french", "do you speak french", "can we speak french",
           "can you speak french", "can we do it in french", "can we do this in french",
           "i speak french", "i want french", "i want to speak french", "i would like french",
           "i d like french", "i prefer french", "i d prefer french", "i would prefer french",
           "switch to french", "francais", "en francais", "parlez vous francais",
           "vous parlez francais", "parlez francais", "on peut parler francais",
           "on peut parler en francais", "je parle francais", "je prefere le francais",
           "je prefere en francais", "je voudrais en francais", "le francais",
           "french language", "the french version", "je ne parle pas anglais",
           "je parle pas anglais", "je ne comprends pas l anglais", "i don t speak english",
           "i do not speak english", "i don t understand english"),
    "fr": ("anglais", "en anglais", "l anglais", "parlez vous anglais", "je parle anglais",
           "je prefere l anglais", "je prefere en anglais", "on peut parler anglais",
           "on peut faire en anglais", "passer en anglais", "passez en anglais", "english",
           "in english", "do you speak english", "can we speak english", "can you speak english",
           "speak english", "i speak english", "i prefer english", "i d prefer english",
           "i would prefer english", "i want english", "can we do it in english",
           "can we do this in english", "switch to english", "english version",
           "the english version", "vous parlez anglais", "je voudrais en anglais",
           "je ne parle pas francais", "je parle pas francais", "je ne comprends pas le francais",
           "i don t speak french", "i do not speak french", "i don t understand french"),
}


def is_stop_request(text: str, lang: Lang) -> bool:
    """ "Stop", "no, I have to go", and nothing else: "we had to stop buying meat" is an answer."""
    return _only(text, _STOP[lang], lang,
                 asides=(*_ASIDES[lang], "yes", "yeah", "no", "nope", "oui", "non"))


def is_erase_request(text: str, lang: Lang) -> bool:
    """ "Delete my answers", said as a request, about all of them, and nothing else."""
    words = _without_lead(_norm(text), _ERASE_LEAD[lang])
    # "I want my answers deleted": there, "I want" is part of the request.
    for start in dict.fromkeys((words, _without_lead(
            _norm(text), (*_FILLERS[lang], *_ASIDES[lang], "yes", "no")))):
        match = _ERASE[lang].match(start)
        if match and not _leftover(start[match.end():], _ERASE_TAIL[lang]):
            return True
    return False


def language_request(text: str, lang: Lang) -> Lang | None:
    """The other language, when the caller asks for it and says nothing else."""
    if not _only(text, _LANGUAGE[lang], lang, asides=(
            *_FILLERS["en"], *_FILLERS["fr"], *_ASIDES["en"], *_ASIDES["fr"], "yes", "no", "oui",
            "non", "if possible", "si possible", "est ce qu")):
        return None
    return "fr" if lang == "en" else "en"


_THATS_IT = {
    "en": ("that s right", "that s correct", "that s it", "right", "correct", "exactly", "true",
           "indeed", "mhm", "mm hmm", "mmhmm", "uh huh"),
    "fr": ("c est ca", "c est bien ca", "c est exact", "c est juste", "exact", "exactement",
           "voila", "correct", "effectivement", "en effet", "tout juste", "si", "mhm"),
}
_NOT_THAT = {
    "en": ("wrong", "incorrect", "not right", "not correct", "not true", "not it", "not quite",
           "not exactly", "didn t say", "did not say", "never said"),
    "fr": ("faux", "incorrect", "pas ca", "pas cela", "pas exact", "pas exactement", "pas correct",
           "pas vrai", "pas juste", "pas tout a fait", "pas dit"),
}


def _after_yes(text: str, lang: Lang) -> str | None:
    """What follows the yes that a sentence begins with. None when it does not begin with one."""
    words = _norm(text)
    lead = "|".join(re.escape(p) for p in sorted(
        map(_norm, (*_FILLERS[lang], *_ASIDES[lang])), key=len, reverse=True))
    yes = "|".join(re.escape(p) for p in sorted(
        map(_norm, (*_YES[lang], *_THATS_IT[lang])), key=len, reverse=True))
    match = re.match(rf"(?:(?:{lead}) )*(?:(?:{yes})(?: |$))+", words)
    return words[match.end():] if match else None


def says_no(text: str, lang: Lang) -> bool:
    """The caller does not agree with what was said back: "no, six", "that's not right". A
    negation after a yes is about something else: "Yes, not counting the baby"."""
    words = _norm(text)
    if any(_present(words, phrase) for phrase in _NOT_THAT[lang]):
        return True
    rest = _after_yes(text, lang)
    if rest is None:
        return _negated(words, lang)
    rest = _without_lead(rest, (*_FILLERS[lang], *_ASIDES[lang]))
    return _begins_with(rest, _NO[lang]) and not _begins_with(rest, _NOT_A_NEGATION[lang])


def is_nothing_to_change(text: str, lang: Lang) -> bool:
    """The end of the wrap-up: "no", "that's all"."""
    return _only(text, _NOTHING_TO_CHANGE[lang], lang, asides=_ASIDES[lang])


def is_backchannel(text: str, lang: Lang) -> bool:
    """ "Okay", "mm-hmm": over a question, the caller is listening, not answering."""
    words = _norm(text)
    return bool(words) and "?" not in text and not _leftover(words, _BACKCHANNEL[lang])


_HESITATION = {
    "en": ("um", "uh", "uhm", "er", "erm", "hm", "hmm", "mm", "mmm", "ah", "oh", "well", "so",
           "let me see", "let s see", "let me think", "let me think about it"),
    "fr": ("euh", "heu", "hm", "hmm", "hum", "mm", "mmm", "mmh", "ah", "oh", "ben", "bah", "alors",
           "bon", "voyons", "voyons voir", "attendez", "laissez moi reflechir", "je reflechis"),
}
_HERE = {
    "en": ("yes", "yeah", "yep", "yup", "ok", "okay", "sure", "right", "mhm", "mm hmm", "mmhmm",
           "uh huh", "here", "i m here", "i am here", "still here", "i m still here",
           "i am still here", "yes i am", "i am", "we re here", "hello", "hi", "go ahead", "go on",
           "i m listening", "i can hear you", "i hear you"),
    "fr": ("oui", "ouais", "ok", "okay", "d accord", "mhm", "je suis la", "toujours la",
           "je suis toujours la", "on est la", "nous sommes la", "allo", "bonjour", "allez y",
           "je vous ecoute", "j ecoute", "je vous entends", "present", "presente"),
}


def is_hesitation(text: str, lang: Lang) -> bool:
    """ "Um", "let me see": the caller is thinking, and the answer is still to come. "Mm-hmm" is a
    way to say yes."""
    words = _norm(text)
    return (bool(words) and "?" not in text and not _present(words, "mm hmm")
            and not _leftover(words, _HESITATION[lang]))


def is_here(text: str, lang: Lang) -> bool:
    """ "Yes, I'm still here", "hello?", and nothing else: the reply to "Are you still there?"."""
    return _only(text, _HERE[lang], lang, asides=_ASIDES[lang])


def is_small_talk(text: str, lang: Lang) -> bool:
    """ "Hello?", "oh, okay": what people say while an announcement is being read. Nothing that
    needs a reply, and not a yes."""
    listening = [p for p in _BACKCHANNEL[lang]
                 if p not in ("yes", "yeah", "yep", "sure", "oui", "ouais")]
    return "?" not in text.rstrip("? ") and not _leftover(
        _norm(text), (*_FILLERS["en"], *_FILLERS["fr"], *listening))


_WHY = {
    "en": re.compile(r"^(?:but |so |and )?(?:why(?! not)(?!\w)|what (?:is|s) (?:it|this|that) for|"
                     r"what for|what do you need (?:it|this|that) for)"),
    "fr": re.compile(r"^(?:mais |et |alors )?(?:pourquoi(?! pas)(?!\w)|c est pour quoi|"
                     r"ca sert a quoi|a quoi ca sert)"),
}
_AGAIN = {
    "en": ("repeat", "repeat that", "repeat please", "repeat the question", "can you repeat",
           "can you repeat that", "could you repeat", "could you repeat that", "say again",
           "say that again", "can you say that again", "pardon", "pardon me", "excuse me", "what",
           "what did you say", "what was that", "i didn t hear", "i didn t hear you",
           "i didn t get that", "i didn t understand", "i don t understand", "one more time",
           "what was the question", "what is the question", "what s the question",
           "repeat the question please", "can you repeat the question",
           "could you repeat the question", "come again", "again", "again please", "say it again",
           "can you say it again", "sorry", "huh"),
    "fr": ("repetez", "repete", "pouvez vous repeter", "vous pouvez repeter", "peux tu repeter",
           "repetez la question", "pardon", "comment", "quoi", "hein", "vous dites",
           "qu est ce que vous dites", "je n ai pas entendu", "j ai pas entendu",
           "je n ai pas compris", "j ai pas compris", "je ne comprends pas", "encore une fois",
           "pouvez vous repeter la question", "vous pouvez repeter la question",
           "c etait quoi la question", "c est quoi la question", "quelle etait la question",
           "quelle est la question", "quelle question"),
}


def asks_why(text: str, lang: Lang) -> bool:
    """ "Why do you ask?" Used when the model is down; it handles this itself otherwise."""
    return _WHY[lang].search(_norm(text)) is not None


def asks_to_repeat(text: str, lang: Lang) -> bool:
    """ "Pardon?", "can you repeat that?" Used when the model is down."""
    found, rest = _take_out(_norm(text), _AGAIN[lang])
    return bool(found) and not _leftover(rest, _FILLERS[lang])


_NUMBER_CARRIERS = {
    "en": (*_FILLERS["en"], "about", "around", "roughly", "approximately", "maybe", "probably",
           "only", "or so", "ish", "we", "we re", "we are", "are", "there", "there s",
           "there are", "is", "it", "it s", "it was", "was", "i", "i d", "say", "think", "guess",
           "of", "us", "people", "persons", "person", "in", "my", "our", "the", "a", "house",
           "household", "home", "family", "dollars", "dollar", "bucks", "usd", "days", "day",
           "times", "spent", "we ve", "have", "got", "had", "with me", "including me",
           "counting me", "me included", "counting myself", "including myself", "altogether",
           "in total", "total", "all", "on food", "last week", "this week"),
    "fr": (*_FILLERS["fr"], "environ", "a peu pres", "peut etre", "autour de", "dans les",
           "presque", "seulement", "on", "est", "on est", "nous", "sommes", "nous sommes", "il",
           "y", "a", "il y a", "y a", "c est", "je", "j", "ai", "dirais", "pense", "crois",
           "personnes", "personne", "dans", "mon", "ma", "notre", "le", "la", "les", "foyer",
           "maison", "famille", "chez moi", "chez nous", "avec moi", "moi compris",
           "moi comprise", "y compris moi", "moi y compris", "dollars", "dollar", "jours", "jour",
           "fois", "depense", "avons", "en tout", "au total", "de", "du", "des", "d",
           "cette semaine", "la semaine", "vit", "vivent", "a la maison"),
}
_WITH_SOMEONE = {
    "en": re.compile(r"(?<!\w)(?:me|myself|i) (?:and|plus)(?!\w)|"
                     r"(?<!\w)(?:and|plus) (?:me|myself)(?!\w)|"
                     r"(?<!\w)(?:people|persons|others) with me(?!\w)"),
    "fr": re.compile(r"(?<!\w)moi (?:et|plus)(?!\w)|(?<!\w)(?:et|plus) moi(?!\w)|"
                     r"(?<!\w)personnes? avec moi(?!\w)"),
}
""" "Me and two people" is three: these numbers need the model."""

_UNITS = {
    "en": {"dollars": {"dollar", "dollars", "buck", "bucks", "usd"},
           "days": {"day", "days", "time", "times"}, None: {"people", "person", "persons"}},
    "fr": {"dollars": {"dollar", "dollars"}, "days": {"jour", "jours", "fois"},
           None: {"personne", "personnes"}},
}


def _names_another_unit(step: Step, words: str, lang: Lang) -> bool:
    """ "Five people" is not a number of days."""
    others = set().union(*(names for unit, names in _UNITS[lang].items() if unit != step.unit))
    return not others.isdisjoint(words.split())


_CHOICE_CARRIERS = {
    "en": (*_FILLERS["en"], "at", "at the", "in", "in the", "from", "from the", "the", "a", "an",
           "to", "to the", "mostly", "usually", "mainly", "often", "always", "i", "we", "buy",
           "go", "shop", "it", "it s", "that", "is", "was", "my", "our", "i think", "i d say",
           "i guess", "probably", "maybe", "for me", "for us", "a bit", "a little", "a lot",
           "much", "way", "pay", "we re", "i m", "definitely", "first", "option", "number", "they",
           "they ve", "prices", "price", "everything", "has", "have", "food"),
    "fr": (*_FILLERS["fr"], "au", "aux", "a", "a la", "le", "la", "les", "l", "un", "une", "des",
           "de", "du", "d", "dans", "dans le", "dans la", "dans un", "dans une", "chez", "plutot",
           "surtout", "souvent", "toujours", "principalement", "je", "j", "on", "nous", "achete",
           "vais", "va", "c est", "c etait", "je pense", "je crois", "je dirais", "pour moi",
           "pour nous", "peut etre", "un peu", "en premier", "d abord", "numero", "option",
           "nettement", "clairement", "cher", "chere", "ca", "ont", "prix", "les prix", "tout"),
}
_YES_NO_CARRIERS = {
    "en": (*_FILLERS["en"], "we did", "i did", "they did", "she did", "he did", "it did",
           "someone did", "it has", "we have", "i have", "unfortunately", "sadly",
           "i m afraid so", "of course", "definitely", "absolutely", "certainly", "thank god",
           "thankfully", "luckily", "nobody", "no one", "nobody did", "no one did", "we didn t",
           "i didn t", "they didn t", "it didn t", "we haven t", "i haven t", "it hasn t",
           "of course not", "definitely not", "absolutely not", "not that i know",
           "not that i know of"),
    "fr": (*_FILLERS["fr"], "malheureusement", "helas", "bien sur", "tout a fait", "absolument",
           "certainement", "heureusement", "personne", "dieu merci", "c est arrive",
           "ca n est pas arrive", "ce n est pas arrive", "ca n est arrive a personne",
           "c est pas arrive", "pas chez nous", "pas chez moi"),
}
_ASKING = {
    "en": re.compile(r"^(?:why|what|who|how|when|where|which|can|could|do|does|is|are|will|"
                     r"would|repeat|say|sorry|pardon|excuse|wait|hold)(?!\w)"),
    "fr": re.compile(r"^(?:pourquoi|quoi|qui|quel|quelle|comment|quand|ou|est ce|qu est ce|"
                     r"c est quoi|pouvez|peux|repetez|pardon|attendez|excusez)(?!\w)"),
}


def plain_answer(step: Step, text: str, lang: Lang) -> Proposal | None:
    """An answer that needs no interpretation: an option label, a plain yes or no, one number,
    "I don't know". For an open question, the words themselves, when they do not look like a
    question or a remark to the interviewer. None: not plain.
    """
    normal = _norm(text)
    if not normal or "?" in text:
        return None
    quote = text.strip()
    if _only(text, _DONT_KNOW[lang], lang):
        return Proposal(step.id, "dont_know", quote=quote)
    if _only(text, _SKIP[lang], lang):
        return Proposal(step.id, "refused", quote=quote)

    if step.type == "numeric":
        phrases = _phrases(step, lang)
        reading = spoken_numbers(text, lang, phrases)
        if (reading.alternatives or len(reading.values) != 1 or _WITH_SOMEONE[lang].search(normal)
                or _names_another_unit(step, normal, lang)):
            return None
        if _leftover(" ".join(scan(text, lang).other_words(phrases)), _NUMBER_CARRIERS[lang]):
            return None
        return Proposal(step.id, "number", number=next(iter(reading.values)), quote=quote)

    if step.type == "open_short":
        if (is_backchannel(text, lang) or is_stop_request(text, lang)
                or is_erase_request(text, lang) or _ASKING[lang].search(normal)
                or not _leftover(normal, _FILLERS[lang])):
            return None
        return Proposal(step.id, "words", quote=quote)

    code = rules_opinion(step, text, lang)
    if code is not None:
        carriers = _YES_NO_CARRIERS if step.type == "yes_no" else _CHOICE_CARRIERS
        if not _leftover(_codes_said(step, text, lang).rest, carriers[lang]):
            return Proposal(step.id, "option", option=code, quote=quote)
        return None
    # "Two", "number two": the key of an option, said aloud.
    found = scan(text, lang)
    if len(found.groups) == 1 and len(found.groups[0].values) == 1 and not _leftover(
            " ".join(found.other_words()), (*_FILLERS[lang], "number", "option", "press", "key",
                                            "the", "numero", "touche", "le", "la")):
        option = step.option_by_dtmf(_plain(found.groups[0].values[0]))
        if option is not None:
            return Proposal(step.id, "option", option=option.code, quote=quote)
    return None
