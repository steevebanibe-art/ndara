"""Numbers as people say them, in English and French (design, section 9).

`coding.parse_numbers` drops the punctuation ("$120.50" becomes 12050) and knows number words in
French only. This parser answers another question: which values can these words mean? The model
proposes a value; the caller must have said it.

"Two fifty" can be 250, 2.5, or a 2 and a 50. All of them come back, and nothing is chosen here.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .types import Lang


@dataclass(frozen=True)
class NumberReading:
    values: frozenset[float]
    alternatives: bool                   # "three or four", "between 50 and 60"
    approximate: bool                    # "about", "around", "une vingtaine"


# --------------------------------------------------------------------------
# Words
# --------------------------------------------------------------------------

_EN_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_EN_TENS = {w: 10 * i for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)} | {"fourty": 40}
_EN_SCALES = {"hundred": 100, "hundreds": 100, "thousand": 1000, "thousands": 1000,
              "grand": 1000, "million": 1_000_000}

_FR_UNITS = {w: i for i, w in enumerate(
    "zero un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze "
    "seize".split())} | {"une": 1}
_FR_TENS = {"vingt": 20, "trente": 30, "quarante": 40, "cinquante": 50, "soixante": 60,
            "septante": 70, "huitante": 80, "octante": 80, "nonante": 90}
_FR_NOUNS = {"dizaine": 10, "douzaine": 12, "quinzaine": 15, "vingtaine": 20, "trentaine": 30,
             "quarantaine": 40, "cinquantaine": 50, "soixantaine": 60, "centaine": 100,
             "millier": 1000}

_VAGUE = {"en": {"few", "several", "many", "some"},
          "fr": {"quelques", "plusieurs", "des", "certaines"}}
"""Before a scale, no value can be read: "a few hundred" is not a hundred."""

_CHOICE = {"en": {"or", "to", "through", "maybe"}, "fr": {"ou", "a", "peut", "etre", "voire"}}
_BETWEEN = {"en": ("between", "and"), "fr": ("entre", "et")}

_APPROX = {
    "en": ("about", "around", "roughly", "approximately", "maybe", "probably", "almost", "nearly",
           "close to", "something like", "more or less", "at least", "at most", "over", "under",
           "more than", "less than", "up to", "or so", "ish", "give or take", "i guess",
           "i think", "i d say"),
    "fr": ("environ", "a peu pres", "peut etre", "presque", "autour de", "dans les",
           "plus ou moins", "pres de", "au moins", "au plus", "plus de", "moins de", "a peine",
           "je crois", "je pense", "je dirais", "grosso modo", "jusqu a", "disons"),
}

# "One" and "un" are often not a quantity: "the one near my house", "un peu". They count when
# something that can be counted follows, or nothing at all.
_COUNTED = {
    "en": {"person", "people", "day", "days", "dollar", "dollars", "buck", "bucks", "time",
           "times", "only", "adult", "us", "usd", "cent", "cents", "please"},
    "fr": {"personne", "personnes", "jour", "jours", "dollar", "dollars", "fois", "seul",
           "seule", "seulement", "adulte", "euro", "euros", "centime", "centimes", "sur"},
}
_NOT_A_COUNT_BEFORE = {"no", "this", "that", "which", "the", "last", "any", "every", "each",
                       "another", "l", "aucun", "chacun", "quelqu"}

_CURRENCY = {"dollar", "dollars", "buck", "bucks", "usd", "euro", "euros"}
_CENTS = {"en": {"cent", "cents"}, "fr": {"centime", "centimes"}}   # French "cents" is hundreds


def fold(text: str) -> str:
    """Lower case, no accents, plain apostrophes. Punctuation stays."""
    text = (text or "").lower().replace("œ", "oe").replace("æ", "ae").replace("’", "'")
    return "".join(c for c in unicodedata.normalize("NFD", text)
                   if unicodedata.category(c) != "Mn")


# --------------------------------------------------------------------------
# Tokens
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Token:
    kind: str                            # word | number | mark
    text: str
    values: tuple[float, ...] = ()       # number tokens only
    pair: tuple[float, float] | None = None   # "2:50": two numbers side by side


_SPACE_GROUP = re.compile(r"(?<![\d.,])(\d{1,3}(?:[ \u00a0\u202f]\d{3})+)(?![\d])")
_THIN_GROUP = re.compile(r"(?<![\d.,])(\d{1,3}(?:[\u00a0\u202f]\d{3})+)(?![\d])")
_TOKEN = re.compile(r"\d+(?:[.,:]\d+)*(?:[a-z]+)?|[^\W\d_]+|[^\w\s]|_")
_ORDINAL = re.compile(r"(?:st|nd|rd|th|e|er|ere|eme|ieme)$")


def _digits(text: str, lang: Lang) -> list[Token]:
    match = re.match(r"([\d.,:]+)([a-z]*)$", text)
    if not match:
        return [Token("word", text)]
    body, suffix = match.groups()
    if suffix and suffix != "k":
        # "3rd" is not a quantity; "4people" and "120usd" are a number and a word.
        if _ORDINAL.fullmatch(suffix):
            return [Token("word", text)]
        return [*_digits(body, lang), Token("word", suffix)]
    factor = 1000 if suffix == "k" else 1

    def one(*values: float) -> list[Token]:
        return [Token("number", body, tuple(v * factor for v in values))]

    if re.fullmatch(r"\d+", body):
        return one(float(body))
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", body) and not (
            lang == "fr" and body.count(",") == 1 and "." not in body):
        return one(float(body.replace(",", "")))
    if lang == "fr" and re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", body):
        whole = float(body.replace(".", "").replace(",", "."))
        if body.count(".") == 1 and "," not in body:
            return one(whole, float(body))            # "1.250": 1250, or the decimal number
        return one(whole)
    if re.fullmatch(r"\d+\.\d+", body):
        return one(float(body))
    if re.fullmatch(r"\d+,\d+", body):
        if lang == "fr":
            whole, decimals = body.split(",")
            value = float(f"{whole}.{decimals}")
            return one(value, float(whole + decimals)) if len(decimals) == 3 else one(value)
        left, right = body.split(",")                 # "4,5" in English: two numbers
        return [*_digits(left, lang), Token("mark", ","), *_digits(right, lang)]
    if re.fullmatch(r"\d+:\d\d", body):               # "two fifty" written as a time
        left, right = body.split(":")
        return [Token("number", body, (float(left), float(right)), (float(left), float(right)))]
    return [Token("word", text)]                      # a date, a phone number: not a quantity


def tokenize(text: str, lang: Lang) -> list[Token]:
    """Words, numbers and marks. A hyphen inside a word disappears; between digits it stays."""
    text = fold(text)
    group = _SPACE_GROUP if lang == "fr" else _THIN_GROUP
    text = group.sub(lambda m: re.sub(r"\s", "", m.group(1)), text)
    text = re.sub(r"[\u2013\u2212]", "-", text).replace("\u2014", " , ")
    text = re.sub(r"(?<=[^\W\d_])-(?=[^\W\d_])", " ", text)
    tokens: list[Token] = []
    for raw in _TOKEN.findall(text):
        if raw[0].isdigit():
            tokens.extend(_digits(raw, lang))
        elif raw[0].isalpha():
            if raw.endswith("ish") and raw[:-3] in (_EN_UNITS | _EN_TENS):
                tokens += [Token("word", raw[:-3]), Token("word", "ish")]
            else:
                tokens.append(Token("word", raw))
        elif raw not in "$€£%'\"":
            tokens.append(Token("mark", raw))
    return tokens


# --------------------------------------------------------------------------
# One number
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Group:
    """One number found in the text: tokens `start` to `end` (not included)."""

    start: int
    end: int
    values: tuple[float, ...]
    scale: int = 1                       # 100 in "three hundred": "two or three hundred"
    approximate: bool = False
    pair: tuple[float, float] | None = None


class _Words:
    def __init__(self, tokens: Sequence[Token], lang: Lang) -> None:
        self.tokens = tokens
        self.lang = lang

    def word(self, i: int) -> str:
        if 0 <= i < len(self.tokens) and self.tokens[i].kind == "word":
            return self.tokens[i].text
        return ""

    def digits(self, i: int) -> Token | None:
        if 0 <= i < len(self.tokens) and self.tokens[i].kind == "number":
            return self.tokens[i]
        return None

    def number_at(self, i: int) -> Group | None:
        return self._english(i) if self.lang == "en" else self._french(i)

    # Both parsers return (value, next index) from their small helpers, or None.

    def _plain_digits(self, i: int, limit: float) -> tuple[float, int] | None:
        token = self.digits(i)
        if token and token.pair is None and len(token.values) == 1 and token.values[0] < limit:
            return token.values[0], i + 1
        return None

    def _decimals(self, i: int, units: Mapping[str, int]) -> tuple[float, int] | None:
        """The digits after "point" or "virgule"."""
        text, j = "", i
        while True:
            if self.word(j) in units and units[self.word(j)] < 10:
                text += str(units[self.word(j)])
            elif (token := self.digits(j)) and token.text.isdigit():
                text += token.text
            elif not text and self.word(j) in (_EN_TENS | _FR_TENS):
                text += str((_EN_TENS | _FR_TENS)[self.word(j)])
            else:
                break
            j += 1
        return (float(f"0.{text}"), j) if text else None

    # -- English --

    def _en_100(self, i: int) -> tuple[float, int] | None:
        word = self.word(i)
        if word in _EN_TENS:
            unit = _EN_UNITS.get(self.word(i + 1), 0)
            if 1 <= unit <= 9:
                return _EN_TENS[word] + unit, i + 2
            return _EN_TENS[word], i + 1
        if word in _EN_UNITS:
            return _EN_UNITS[word], i + 1
        return self._plain_digits(i, 100)

    def _en_1000(self, i: int) -> tuple[float, int, int] | None:
        """Value, next index, scale."""
        if self.word(i) == "a" and self.word(i + 1) == "hundred":
            base, j, scale = 100.0, i + 2, 1
        elif self.word(i) == "hundred":
            base, j, scale = 100.0, i + 1, 1
        else:
            small = self._en_100(i)
            if small is None:
                return None
            if self.word(small[1]) != "hundred":
                return small[0], small[1], 1
            base, j, scale = small[0] * 100, small[1] + 1, 100
        k = j + 1 if self.word(j) == "and" else j
        rest = self._en_100(k)
        if rest and rest[0] > 0 and not (k > j and self.word(rest[1]) == "hundred"):
            return base + rest[0], rest[1], 1
        return base, j, scale

    def _english(self, i: int) -> Group | None:
        word = self.word(i)
        if word == "half" and self.word(i + 1) in ("a", "dozen"):
            j = i + 1 + (self.word(i + 1) == "a")
            return Group(i, j + 1, (6.0,)) if self.word(j) == "dozen" else None
        if word in ("once", "twice"):
            return Group(i, i + 1, (1.0 if word == "once" else 2.0,))
        if word in ("a", "couple"):
            j = i + (word == "a")
            if self.word(j) == "half" and self.word(j + 1) == "dozen":
                return Group(i, j + 2, (6.0,))
            if self.word(j) == "couple":
                k = j + 1 + (self.word(j + 1) == "of")
                scale = {"hundred": 100, "thousand": 1000, "dozen": 12}.get(self.word(k))
                if scale:
                    return Group(i, k + 1, (2.0 * scale,), approximate=True)
                return Group(i, j + 1, (2.0,), approximate=True)
            if word == "a" and self.word(j) in ("dozen", "thousand", "grand", "million"):
                if self.word(j) == "grand" and self.word(j + 1) == "total":
                    return None
                value = 12.0 if self.word(j) == "dozen" else float(_EN_SCALES[self.word(j)])
                return self._en_after_thousand(i, j + 1, value)
            if word == "a" and self.word(j) != "hundred":
                return None
        if word in ("hundred", "hundreds", "thousand", "thousands", "dozen", "dozens"):
            if word.endswith("s") or self.word(i - 1) in _VAGUE["en"]:
                return None
            if word == "dozen":
                return Group(i, i + 1, (12.0,))
            if word == "thousand":
                return self._en_after_thousand(i, i + 1, 1000.0)

        token = self.digits(i)
        if token and (token.pair or len(token.values) > 1 or token.values[0] >= 100
                      or token.values[0] != int(token.values[0])):
            scale = _EN_SCALES.get(self.word(i + 1), 12 if self.word(i + 1) == "dozen" else 0)
            if scale and token.pair is None:
                return Group(i, i + 2, tuple(v * scale for v in token.values), scale)
            return Group(i, i + 1, token.values, pair=token.pair)

        found = self._en_1000(i)
        if found is None:
            return None
        value, j, scale = found
        if self.word(j) == "and" and self.word(j + 1) == "a" and self.word(j + 2) == "half":
            value, j, scale = value + 0.5, j + 3, 1
        elif self.word(j) == "point" and (decimals := self._decimals(j + 1, _EN_UNITS)):
            value, j, scale = value + decimals[0], decimals[1], 1
        if self.word(j) == "dozen":
            return Group(i, j + 1, (value * 12,), 12)
        if self.word(j) in ("hundred", "thousand", "grand", "million"):
            factor = _EN_SCALES[self.word(j)]
            if factor == 100:
                return Group(i, j + 1, (value * 100,), 100)
            group = self._en_after_thousand(i, j + 1, value * factor)
            return Group(i, group.end, group.values, factor if group.end == j + 1 else 1)
        return Group(i, j, (value,), scale)

    def _en_after_thousand(self, start: int, j: int, base: float) -> Group:
        k = j + 1 if self.word(j) == "and" else j
        rest = self._en_1000(k) if base >= 1000 else None
        if rest and 0 < rest[0] < 1000 and self.word(rest[1]) != "thousand":
            return Group(start, rest[1], (base + rest[0],))
        return Group(start, j, (base,))

    # -- French --

    def _fr_20(self, i: int) -> tuple[float, int] | None:
        word = self.word(i)
        if word not in _FR_UNITS:
            return None
        if word == "dix" and _FR_UNITS.get(self.word(i + 1)) in (7, 8, 9):
            return 10 + _FR_UNITS[self.word(i + 1)], i + 2
        return _FR_UNITS[word], i + 1

    def _fr_100(self, i: int) -> tuple[float, int] | None:
        word = self.word(i)
        if word == "quatre" and self.word(i + 1) in ("vingt", "vingts"):
            rest = self._fr_20(i + 2)
            return (80 + rest[0], rest[1]) if rest and rest[0] > 0 else (80, i + 2)
        if word in _FR_TENS:
            base = _FR_TENS[word]
            if self.word(i + 1) == "et":
                after = self.word(i + 2)
                if after in ("un", "une") or (after == "onze" and base == 60):
                    return base + _FR_UNITS[after], i + 3
                return base, i + 1
            rest = self._fr_20(i + 1)
            if rest and 0 < rest[0] < (20 if base == 60 else 10):
                return base + rest[0], rest[1]
            return base, i + 1
        return self._fr_20(i) or self._plain_digits(i, 100)

    def _fr_1000(self, i: int) -> tuple[float, int, int] | None:
        if self.word(i) in ("cent", "cents"):
            base, j, scale = 100.0, i + 1, 1
        else:
            small = self._fr_100(i)
            if small is None:
                return None
            if self.word(small[1]) not in ("cent", "cents") or small[0] < 2:
                return small[0], small[1], 1
            base, j, scale = small[0] * 100, small[1] + 1, 100
        rest = self._fr_100(j)
        if rest and rest[0] > 0 and self.word(rest[1]) not in ("cent", "cents"):
            return base + rest[0], rest[1], 1
        return base, j, scale

    def _french(self, i: int) -> Group | None:
        word = self.word(i)
        if word == "demi" and self.word(i + 1) == "douzaine":
            return Group(i, i + 2, (6.0,))
        noun = word[:-1] if word.endswith("s") else word
        if noun in _FR_NOUNS:                          # no number before it
            if word.endswith("s") or self.word(i - 1) in _VAGUE["fr"]:
                return None
            return Group(i, i + 1, (float(_FR_NOUNS[noun]),), approximate=noun != "douzaine")

        token = self.digits(i)
        if token and (token.pair or len(token.values) > 1 or token.values[0] >= 100
                      or token.values[0] != int(token.values[0])):
            scale = {"mille": 1000, "million": 1_000_000, "millions": 1_000_000}.get(
                self.word(i + 1), 0)
            if scale and token.pair is None:
                return Group(i, i + 2, tuple(v * scale for v in token.values), scale)
            return Group(i, i + 1, token.values, pair=token.pair)

        if word == "mille":
            value, j, scale = 1.0, i, 1
        else:
            found = self._fr_1000(i)
            if found is None:
                return None
            value, j, scale = found
        after = self.word(j)
        noun = after[:-1] if after.endswith("s") else after
        if noun == "demi" and self.word(j + 1) == "douzaine":
            return Group(i, j + 2, (6.0 * value,))
        if noun in _FR_NOUNS:
            return Group(i, j + 1, (value * _FR_NOUNS[noun],), _FR_NOUNS[noun],
                         approximate=noun != "douzaine")
        if after == "et" and self.word(j + 1) in ("demi", "demie"):
            return Group(i, j + 2, (value + 0.5,))
        if after == "virgule" and (decimals := self._decimals(j + 1, _FR_UNITS)):
            return Group(i, decimals[1], (value + decimals[0],))
        if after in ("mille", "milles", "million", "millions"):
            factor = 1000 if after.startswith("mille") else 1_000_000
            rest = self._fr_1000(j + 1)
            if rest and 0 < rest[0] < 1000:
                return Group(i, rest[1], (value * factor + rest[0],))
            return Group(i, j + 1, (value * factor,), factor if value > 1 else 1)
        return Group(i, j, (value,), scale)


# --------------------------------------------------------------------------
# All the numbers of a sentence
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Scan:
    tokens: tuple[Token, ...]
    groups: tuple[Group, ...]
    lang: Lang

    def other_words(self, phrases: Mapping[str, float] | None = None) -> list[str]:
        """The words that belong to no number, nor to one of the usual answers without one."""
        _, used = _phrases_said(self.tokens, phrases or {}, self.lang)
        used |= {i for g in self.groups for i in range(g.start, g.end)}
        return [t.text for i, t in enumerate(self.tokens) if t.kind == "word" and i not in used]


def scan(text: str, lang: Lang) -> Scan:
    tokens = tokenize(text, lang)
    words = _Words(tokens, lang)
    groups: list[Group] = []
    i = 0
    while i < len(tokens):
        group = words.number_at(i)
        if group is None:
            i += 1
            continue
        i = group.end
        if _is_pronoun(words, group):
            continue
        price = _with_cents(words, groups[-1] if groups else None, group)
        if price is None:
            groups.append(group)
            continue
        if groups and price.start == groups[-1].start:
            groups.pop()
        groups.append(price)
        i = price.end
    return Scan(tuple(tokens), tuple(groups), lang)


def _with_cents(words: _Words, before: Group | None, group: Group) -> Group | None:
    """ "Fifty cents", "120 dollars and 50 cents", "cent vingt dollars cinquante". The caller may
    give the cents although whole dollars are asked: both amounts are possible values."""
    amount = group.values[-1]
    named = words.word(group.end) in _CENTS[words.lang]
    if not 0 < amount < 100 or amount != int(amount):
        return None
    if before is not None and words.word(before.end) in _CURRENCY:
        between = [t.text for t in words.tokens[before.end + 1:group.start]]
        last = group.end == len(words.tokens) or words.tokens[group.end].kind == "mark"
        whole = before.values[-1]
        if whole == int(whole) and (between in ([], ["and"], ["et"], [","]) if named
                                    else not between and last and amount >= 10):
            return Group(before.start, group.end + named, (whole, whole + amount / 100),
                         approximate=before.approximate or group.approximate)
    return Group(group.start, group.end + 1, (amount / 100,)) if named else None


def _is_pronoun(words: _Words, group: Group) -> bool:
    """ "One" and "un" that count nothing: "the one near my house", "un peu"."""
    if group.end - group.start != 1 or words.word(group.start) not in ("one", "un", "une"):
        return False
    before, after = words.word(group.start - 1), words.word(group.end)
    if before in _NOT_A_COUNT_BEFORE:
        return True
    if not after or after in _COUNTED[words.lang] or after in _CHOICE[words.lang]:
        return False
    if after == "of" and words.word(group.end + 1) in ("us", "seven"):
        return False
    return words.number_at(group.end) is None


def _joined(a: Group, b: Group, lang: Lang) -> set[float]:
    """Two numbers side by side: "two fifty", "one twenty five", "two zero"."""
    left, right = a.values[-1], b.values[-1]
    if left != int(left) or right != int(right):
        return set()
    if 10 <= right <= 99 and 1 <= left <= 99:
        price = left + right / 100
        # In French "deux cinquante" is a price, never two hundred and fifty.
        return {price, left * 100 + right} if lang == "en" else {price}
    if left < 10 and right < 10:                       # digits spelled out
        return {left * 10 + right} if left > 0 else set()
    return set()


def _in_a_row(a: float, b: float) -> bool:
    """Two numbers said one after the other that make one estimate: "three, four", "twenty,
    twenty-five". Not "two fifty"."""
    return 0 < a < b and (b == a + 1 or (a >= 10 and b <= 2 * a and a % 5 == b % 5 == 0))


def _denied(tokens: Sequence[Token], group: Group) -> bool:
    """ "Not four, five": the caller says that four is wrong."""
    before = ["", "", *_nearby(tokens, group.start, 2)]
    return before[-1] in ("not", "t", "pas") and before[-2] not in ("why", "pourquoi", "if", "si")


def spoken_numbers(text: str, lang: Lang,
                   phrases: Mapping[str, float] | None = None) -> NumberReading:
    """Every value these words can mean, whether the last one is a choice, and whether the
    caller gave it as an estimate. `phrases`: usual answers without a number ("every day": 7)."""
    found = scan(text, lang)
    tokens = found.tokens
    said, used = _phrases_said(tokens, phrases or {}, lang)
    groups = [g for g in found.groups
              if not _denied(tokens, g) and not used.issuperset(range(g.start, g.end))]
    values: set[float] = set(said)
    scaled: dict[int, float] = {}
    alternatives = False

    for n, group in enumerate(groups):
        chosen = False
        if group.pair:
            left = Group(0, 0, (group.pair[0],))
            values |= _joined(left, Group(0, 0, (group.pair[1],)), lang)
        if n:
            before = groups[n - 1]
            gap = tokens[before.end:group.start]
            words = [t.text for t in gap if t.kind == "word"]
            marks = [t.text for t in gap if t.kind == "mark"]
            a, b = before.values[-1], group.values[-1]
            shared = group.scale > 1 and before.scale == 1 and a < group.scale
            if not gap:
                values |= _joined(before, group, lang)
                chosen = _in_a_row(a, b / group.scale if shared else b)   # "three four people"
            elif not words and marks == [","]:
                chosen = _in_a_row(a, b / group.scale if shared else b)   # "three, four people"
            elif not words and marks == ["-"]:
                chosen = True                          # "3-4"
            elif words and set(words) <= _CHOICE[lang] and not set(marks) - {","}:
                chosen = True
            elif words == [_BETWEEN[lang][1]] and not marks:
                chosen = _BETWEEN[lang][0] in _nearby(tokens, before.start, 3)
            if chosen and shared:
                scaled[n - 1] = a * group.scale        # "two or three hundred"
        elif _BETWEEN[lang][0] in _nearby(tokens, group.start, 1):
            chosen = True                              # "between fifty..." and nothing more
        alternatives = chosen                          # only the last number decides

    for n, group in enumerate(groups):
        values.update([scaled[n]] if n in scaled else group.values)

    approximate = any(g.approximate for g in groups) or any(
        _estimate(tokens, g, lang) for g in groups)
    return NumberReading(frozenset(values), alternatives, approximate)


_ALMOST = ("almost", "nearly", "not", "t", "practically", "presque", "pas", "quasiment")


def _phrases_said(tokens: Sequence[Token], phrases: Mapping[str, float],
                  lang: Lang) -> tuple[set[float], set[int]]:
    """The values of the usual answers found in the text, and the tokens they use: the "once" of
    "not once" is not a one."""
    words = [(t.text, i) for i, t in enumerate(tokens) if t.kind != "mark"]
    values: set[float] = set()
    used: set[int] = set()
    for phrase, value in phrases.items():
        wanted = [t.text for t in tokenize(phrase, lang) if t.kind != "mark"]
        for start in range(len(words) - len(wanted) + 1):
            place = words[start:start + len(wanted)]
            if [text for text, _ in place] != wanted:
                continue
            used.update(i for _, i in place)
            if not start or words[start - 1][0] not in _ALMOST:
                values.add(float(value))
    return values, used


def _nearby(tokens: Sequence[Token], start: int, reach: int) -> list[str]:
    return [t.text for t in tokens[max(0, start - reach):start] if t.kind == "word"]


def _estimate(tokens: Sequence[Token], group: Group, lang: Lang) -> bool:
    """An estimate word just before the number, or just after it ("or so")."""
    before = " ".join(_nearby(tokens, group.start, 5))
    after = " ".join(t.text for t in tokens[group.end:group.end + 5] if t.kind == "word")
    return any(_has(before, m) or _has(after, m) for m in _APPROX[lang])


def _has(text: str, phrase: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None


# --------------------------------------------------------------------------
# Numbers in words, for the texts the app speaks
# --------------------------------------------------------------------------

def _names(table: Iterable[tuple[str, int]]) -> dict[int, str]:
    names: dict[int, str] = {}
    for word, value in table:
        names.setdefault(value, word)
    return names


_EN_NAMES = _names([*_EN_UNITS.items(), *_EN_TENS.items()])
_FR_NAMES = _names([("zéro", 0), *_FR_UNITS.items(), *_FR_TENS.items()])


def number_words(value: float, lang: Lang) -> str:
    """A whole number in words. The voice does not read digits well, and Twilio leaves them as
    they are. Anything that is not a whole number below a million stays in digits."""
    n = int(value)
    if n != value or not 0 <= n < 1_000_000:
        return f"{value:g}"
    return (_english_words if lang == "en" else _french_words)(n)


def _english_words(n: int) -> str:
    if n in _EN_NAMES:
        return _EN_NAMES[n]
    if n < 100:
        return f"{_EN_NAMES[n // 10 * 10]}-{_EN_NAMES[n % 10]}"
    if n < 1000:
        rest = n % 100
        return f"{_EN_NAMES[n // 100]} hundred" + (f" and {_english_words(rest)}" if rest else "")
    rest = n % 1000
    return f"{_english_words(n // 1000)} thousand" + (f" {_english_words(rest)}" if rest else "")


def _french_words(n: int) -> str:
    if n <= 16 or (n < 70 and n % 10 == 0):
        return _FR_NAMES[n]
    if n < 20:
        return f"dix-{_FR_NAMES[n - 10]}"
    if n < 70:
        tens, unit = _FR_NAMES[n // 10 * 10], n % 10
        return f"{tens} et un" if unit == 1 else f"{tens}-{_FR_NAMES[unit]}"
    if n < 80:
        return "soixante et onze" if n == 71 else f"soixante-{_french_words(n - 60)}"
    if n < 100:
        return "quatre-vingts" if n == 80 else f"quatre-vingt-{_french_words(n - 80)}"
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        head = "cent" if hundreds == 1 else f"{_FR_NAMES[hundreds]} cent"
        if not rest:
            return head + ("s" if hundreds > 1 else "")
        return f"{head} {_french_words(rest)}"
    thousands, rest = divmod(n, 1000)
    head = "mille" if thousands == 1 else f"{_french_words(thousands).rstrip('s')} mille"
    if thousands % 10 in (3, 6) and thousands != 1:    # "trois", "six" keep their final s or x
        head = f"{_french_words(thousands)} mille"
    return head + (f" {_french_words(rest)}" if rest else "")
