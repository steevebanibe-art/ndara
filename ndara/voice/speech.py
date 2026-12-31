"""What the agent says, and what the caller can be assumed to have heard (design, 12.6 and 12.7).

`Speaker` is the only code that sends `text` messages. `SpeechLedger` remembers them, so that a
cut can be placed: which words were played, and how much of the question.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Any

from .config import Locale
from .protocol import text_message
from .quantities import fold
from .types import Clock, Lang, SpeechKind, SpokenItem

SPEECH_MARGIN_S = 1.5
"""Added to an estimated end of playback before acting on it."""

MODEL_WORDS: tuple[SpeechKind, ...] = ("reply", "ack")
"""What the model may have written, and so may repeat the words of a caller."""


@dataclass(frozen=True)
class HeardReport:
    text: str                            # words the caller can be assumed to have heard
    kind: SpeechKind | None              # segment that was cut
    step_id: str | None
    question_fraction: float             # share of the open question played, 0 to 1
    exact: bool                          # False when estimated
    kinds: tuple[SpeechKind, ...] = ()   # every segment of that speech, in order
    share: float = 0.0                   # share of the whole speech that was played, 0 to 1
    fixed: str = ""                      # `text` without what the model may have written
    reply: str = ""                      # what was heard of the last reply of the model


# --------------------------------------------------------------------------
# Cleaning
# --------------------------------------------------------------------------

_LINK_STARTS = ("https://", "http://", "www.")
_CLOSING = {"[": "]", "<": ">", "{": "}"}
_HOLD_LIMIT = 200


def _speakable(char: str) -> str:
    if char in "*`~#|^\\":
        return ""
    if char in "_\n\r\t":
        return " "
    if ord(char) in (0x200D, 0xFE0F, 0x20E3) or unicodedata.category(char) in ("So", "Cs", "Co"):
        return ""
    return char


class SpeechCleaner:
    """Takes out of a stream what must not be spoken: markdown signs, links, emojis, and
    anything in square brackets, which the voice reads as acting directions. Spaces stay."""

    def __init__(self) -> None:
        self._held = ""

    def feed(self, delta: str) -> str:
        text, self._held = self._held + delta, ""
        out: list[str] = []
        i = 0
        while i < len(text):
            char = text[i]
            if char in _CLOSING and not (char == "<" and text[i + 1:i + 2].isspace()):
                end = text.find(_CLOSING[char], i)
                if end >= 0:
                    i = end + 1
                    continue
                if len(text) - i < _HOLD_LIMIT:
                    self._held = text[i:]
                    break
                i += 1                                 # never closed: only the sign goes
                continue
            if char in "hHwW" and (i == 0 or not text[i - 1].isalnum()):
                word = re.match(r"\S*", text[i:]).group().lower()
                ended = i + len(word) < len(text)
                if word.startswith(_LINK_STARTS):
                    if not ended:
                        self._held = text[i:]
                        break
                    i += len(word)
                    continue
                if not ended and any(s.startswith(word) for s in _LINK_STARTS):
                    self._held = text[i:]              # "htt" may become a link
                    break
            out.append(_speakable(char))
            i += 1
        return "".join(out)

    def flush(self) -> str:
        """The end of the stream: a word held for nothing is released."""
        held, self._held = self._held, ""
        if not held or held[0] in _CLOSING or held.lower().startswith(_LINK_STARTS):
            return ""
        return "".join(_speakable(c) for c in held)


def clean_text(text: str) -> str:
    """The same cleaning for a complete text, with single spaces."""
    cleaner = SpeechCleaner()
    return re.sub(r"\s+", " ", cleaner.feed(text) + cleaner.flush()).strip()


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------

@dataclass
class _Segment:
    number: int
    kind: SpeechKind
    text: str
    step_id: str | None
    preemptible: bool
    starts_at: float                     # estimated
    language: str | None
    pace: float                          # characters in a second


def _words(text: str) -> list[tuple[str, int]]:
    """Each word, normalized, with the place where it ends in the original text."""
    return [(fold(m.group()), m.end()) for m in re.finditer(r"[^\W_]+", text)]


def _common_beginning(sent: Sequence[str], played: Sequence[str]) -> tuple[int, int]:
    """How far `played` follows `sent`: words of `sent` reached, words really matched.

    The voice may write a word otherwise ("A.I." and "AI"), so up to two words can be skipped on
    each side.
    """
    i = j = reached = matched = 0
    while i < len(sent) and j < len(played):
        if sent[i] == played[j]:
            i, j = i + 1, j + 1
            reached, matched = i, matched + 1
            continue
        for a, b in ((1, 1), (1, 0), (0, 1), (2, 1), (1, 2), (2, 0), (0, 2), (2, 2)):
            if i + a < len(sent) and j + b < len(played) and sent[i + a] == played[j + b]:
                i, j = i + a, j + b
                break
        else:
            break
    return reached, matched


class SpeechLedger:
    """The speech sent since the agent took the floor, and the best share of each question that
    was ever played.

    `paces`: characters that the voice reads in a second, by language. `chars_per_second` serves
    for the others.
    """

    def __init__(self, clock: Clock, *, chars_per_second: float = 14.0,
                 paces: Mapping[str, float] | None = None) -> None:
        self._clock = clock
        self._pace = chars_per_second
        self._paces = dict(paces or {})
        self._count = 0
        self._active: list[_Segment] = []
        self._ends_at: float | None = None
        self._best: dict[str, float] = {}
        self._last_question: str | None = None

    def new_cycle(self) -> None:
        """A new talk cycle begins. What comes just before stops here if it can be replaced; the
        rest is still played to its end."""
        now = self._clock()
        while self._active and self._active[-1].preemptible:
            gone = self._active.pop()
            self._note(gone, round((now - gone.starts_at) * gone.pace))
            self._ends_at = max(now, gone.starts_at)

    def add(self, item: SpokenItem) -> int:
        """A new segment. Returns its number."""
        now = self._clock()
        self._count += 1
        self._active.append(_Segment(
            self._count, item.kind, "", item.step_id, item.preemptible,
            starts_at=max(self._ends_at or now, now), language=item.language,
            pace=self._paces.get(item.language or "", self._pace)))
        if item.kind == "question" and item.step_id:
            self._last_question = item.step_id
            self._best.setdefault(item.step_id, 0.0)
        self.extend(self._count, item.text)
        return self._count

    def extend(self, segment: int, text: str) -> None:
        """More text for a segment that is still being written."""
        for known in self._active:
            if known.number == segment:
                known.text += text
                now = self._clock()
                self._ends_at = max(self._ends_at or now, now) + len(text) / known.pace

    def playing(self) -> bool:
        return self._ends_at is not None and self._clock() < self._ends_at

    def began_at(self) -> float | None:
        """When the speech in progress was sent, or None when nothing is being said."""
        return self._active[0].starts_at if self._active else None

    def ends_at(self) -> float | None:
        """The estimated end of playback, or None when nothing is being said."""
        return self._ends_at if self._active else None

    def follows(self, played: str) -> bool:
        """Whether these played words belong to the speech in progress."""
        return self._place(played) is not None

    def ends_with(self, played: str) -> bool:
        """Whether these played words are the last ones of the speech in progress. Words that are
        also said earlier in it prove nothing."""
        sent, heard = ([w for w, _ in _words(text)] for text in (self._text(), played))
        places = [i for i in range(len(sent) - len(heard) + 1) if sent[i:i + len(heard)] == heard]
        return bool(heard) and places == [len(sent) - len(heard)]

    def cut(self, played: str | None) -> HeardReport:
        """Playback stopped here. `played`: the words reported by Twilio, or None to estimate
        from the time."""
        text = self._text()
        place = self._place(played) if played is not None else None
        exact = place is not None
        if place is None:
            place = self._estimated_place()
            while 0 < place < len(text) and text[place - 1:place + 1].isalnum():
                place -= 1                             # whole words only
        segment = self._segment_at(place)
        kinds = tuple(s.kind for s in self._active)
        heard = [(s, s.text.strip()[:max(0, place - start)].strip())
                 for s, start in zip(self._active, self._starts())]
        fraction = self._note_questions(place)
        self._close()
        if segment is None:
            return HeardReport("", None, None, fraction, exact)
        return HeardReport(
            text[:place].strip(), segment.kind, segment.step_id, fraction, exact, kinds,
            share=place / len(text) if text else 0.0,
            fixed=" ".join(t for s, t in heard if t and s.kind not in MODEL_WORDS),
            reply=next((t for s, t in reversed(heard) if s.kind == "reply"), ""))

    def finished(self) -> None:
        """Everything that was sent has been heard."""
        self._note_questions(len(self._text()))
        self._close()

    def question_fraction(self, step_id: str) -> float:
        """The largest share of this question played so far."""
        return self._best.get(step_id, 0.0)

    def forget(self, step_id: str) -> None:
        """The question is going to be asked in another language: start again from zero."""
        self._best.pop(step_id, None)

    # -- inside --

    def _close(self) -> None:
        self._active = []
        self._ends_at = None

    def _text(self) -> str:
        return " ".join(s.text.strip() for s in self._active)

    def _starts(self) -> list[int]:
        """The place of each segment in the whole text."""
        starts, at = [], 0
        for segment in self._active:
            starts.append(at)
            at += len(segment.text.strip()) + 1
        return starts

    def _estimated_place(self) -> int:
        """How many characters of the whole text were played, from the time that is left. Each
        language has its own pace."""
        left = max(0.0, (self._ends_at or 0.0) - self._clock())
        place = len(self._text())
        for segment in reversed(self._active):
            seconds = len(segment.text) / segment.pace
            if left < seconds:
                return max(0, place - round(left * segment.pace))
            left -= seconds
            place -= len(segment.text.strip()) + 1     # and the space before it
        return max(0, place)

    def _place(self, played: str) -> int | None:
        """How many characters of the whole text were played. None: these words are not ours."""
        if not self._active:
            return None
        heard = [w for w, _ in _words(played)]
        if not heard:
            return 0
        text, best = self._text(), (0, 0)
        # Twilio may count from the start of the speech, or from its last talk cycle.
        for start in self._starts():
            words = _words(text[start:])
            reached, matched = _common_beginning([w for w, _ in words], heard)
            if matched > best[0]:
                best = (matched, start + words[reached - 1][1])
        if best[0] * 2 < len(heard):
            return None
        return best[1]

    def _segment_at(self, place: int) -> _Segment | None:
        """The segment that was cut. A cut between two segments belongs to the next one."""
        found: _Segment | None = None
        for segment, start in zip(self._active, self._starts()):
            found = segment
            if place < start + len(segment.text.strip().rstrip(".!?… ")):
                break
        return found

    def _note(self, segment: _Segment, played: int) -> None:
        """Remember how much of a question was played, in characters."""
        if segment.kind == "question" and segment.step_id:
            size = max(1, len(segment.text.strip().rstrip(".!?… ")))
            share = min(1.0, max(0.0, played / size))
            self._best[segment.step_id] = max(self._best.get(segment.step_id, 0.0), share)

    def _note_questions(self, place: int) -> float:
        """The same for every segment. Returns the share of the last question."""
        for segment, start in zip(self._active, self._starts()):
            self._note(segment, place - start)
        return self._best.get(self._last_question or "", 1.0)


# --------------------------------------------------------------------------
# Speaker
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class _Cycle:
    """Language and flags of a talk cycle. They count on its first token."""

    language: Lang
    interruptible: bool
    preemptible: bool


class Speaker:
    """The only sender of `text` messages. Keeps the ledger up to date.

    A talk cycle has one language and one set of flags, and ends with exactly one `last: true`.
    """

    def __init__(self, send: Callable[[dict[str, Any]], Awaitable[None]], ledger: SpeechLedger, *,
                 locales: Mapping[str, Locale], language: Lang) -> None:
        self._send = send
        self._ledger = ledger
        self._locales = locales
        self._language = language
        self._cycle: _Cycle | None = None              # open on Twilio's side
        self._cleaner: SpeechCleaner | None = None     # set while a model reply is streamed
        self._segment: int | None = None
        self._spoken = ""
        self._holding = False
        self._held = ""

    @property
    def streaming(self) -> bool:
        """A model reply has begun and is not finished."""
        return self._cleaner is not None

    @property
    def spoken(self) -> str:
        """The text of the last model reply sent so far, cleaned."""
        return self._spoken

    def set_language(self, language: Lang) -> None:
        self._language = language

    async def say(self, items: Sequence[SpokenItem]) -> None:
        """Fixed texts of the app, as one speech.

        Items with the same language and flags go out as a single token, which is also a whole
        talk cycle: it can then be replaced as a whole by the next text. After a streamed reply,
        they join its cycle.
        """
        items = [item for item in items if item.text.strip()]
        for cycle, group in groupby(items, key=self._cycle_for):
            spoken = list(group)
            open_now = self._cycle
            follows = (open_now is not None and open_now.language == cycle.language
                       and open_now.interruptible == cycle.interruptible)
            if open_now is not None and not follows:
                await self._end_cycle()
            elif open_now is not None:
                cycle = open_now
            glue = " " if follows and not self._spoken[-1:].isspace() else ""
            await self._token(glue + " ".join(i.text.strip() for i in spoken), cycle, last=True)
            for item in spoken:
                self._ledger.add(replace(item, preemptible=cycle.preemptible,
                                         language=cycle.language))

    async def begin(self) -> None:
        """A model reply is going to be streamed."""
        self._cleaner = SpeechCleaner()
        self._segment = None
        self._spoken = ""

    async def stream(self, delta: str) -> None:
        if self._cleaner is None:
            await self.begin()
        text = self._cleaner.feed(delta) if self._cleaner else ""
        if self._holding:
            self._held += text
        else:
            await self._reply_text(text)

    async def finish(self, tail: Sequence[SpokenItem] = ()) -> None:
        """The end of the streamed reply, with what the app adds after it."""
        if self._cleaner is not None:
            rest = self._cleaner.flush()
            self._cleaner = None
            await self._reply_text(self._held + rest)
            self._held, self._holding = "", False
        if tail:
            await self.say(tail)
        if self._cycle is not None:
            await self._end_cycle()

    async def abandon(self) -> None:
        """After a cut: drop the text that was held, and close the cycle if it is open."""
        self._cleaner = None
        self._held, self._holding = "", False
        if self._cycle is not None:
            await self._end_cycle()

    def hold(self) -> None:
        """Keep the streamed text instead of sending it: the caller may still be talking."""
        self._holding = True

    async def release(self) -> None:
        held, self._held, self._holding = self._held, "", False
        await self._reply_text(held)

    # -- inside --

    def _cycle_for(self, item: SpokenItem) -> _Cycle:
        return _Cycle(item.language or self._language, item.interruptible, item.preemptible)

    async def _reply_text(self, text: str) -> None:
        if not self._spoken:
            text = text.lstrip()
        if not text:
            return
        cycle = _Cycle(self._language, True, False)
        if self._cycle is not None and self._cycle != cycle:
            await self._end_cycle()
        await self._token(text, cycle, last=False)
        self._spoken += text
        if self._segment is None:
            self._segment = self._ledger.add(
                SpokenItem("reply", text, language=cycle.language))
        else:
            self._ledger.extend(self._segment, text)

    async def _token(self, text: str, cycle: _Cycle, *, last: bool) -> None:
        first = self._cycle is None
        self._cycle = None if last else cycle
        if first:
            self._ledger.new_cycle()
        await self._send(text_message(
            text, last=last,
            interruptible=cycle.interruptible if first else None,
            preemptible=cycle.preemptible if first else None,
            lang=self._locales[cycle.language].code
            if first and cycle.language != self._language and cycle.language in self._locales
            else None))

    async def _end_cycle(self) -> None:
        self._cycle = None
        await self._send(text_message("", last=True))
