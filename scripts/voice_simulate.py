"""A phone call typed in the terminal: the whole voice line without a phone, a key or a network.

    python scripts/voice_simulate.py                   type what the caller says
    python scripts/voice_simulate.py --lang fr
    python scripts/voice_simulate.py --demo            watch a whole call: a cut-in, a question
                                                       back, the keypad, another language
    python scripts/voice_simulate.py --demo outage     the model stops in the middle of the call
    python scripts/voice_simulate.py --no-model        rules and keypad only

The session, the evidence checks, the survey engine and the database are the real ones. Twilio and
the model are the fakes of the tests: a few rules stand in for Claude, so the replies are poorer
than on a real call. Time is simulated: the voice takes as long as it would on the phone, but
nobody has to wait for it.

`--real-model` sends the conversation to the Anthropic API. The owner of the key pays for it, about
0.10 USD per call, so the script asks first.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import os
import re
import shutil
import sys
import textwrap
import time
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from voice_fakes import Call, FakeLLM, OfflineModel, food_pulse  # noqa: E402

from ndara.console import setup as setup_console  # noqa: E402
from ndara.voice.limits import CallGate  # noqa: E402
from ndara.voice.types import LLMError  # noqa: E402

HELP = """\
Type what the caller says. They wait for the end of the voice, then speak. Or:
  /cut WORDS       speak over the voice, 1.5 s from now       /cut 3 WORDS   3 s from now
  /cough           a noise over the voice, without a word
  /key 12#         keys of the phone: # ends a number, * repeats, 9 changes language at the start
  /wait 10         say nothing for 10 s
  /down   /up      the model stops answering, or answers again
  /drop 5          the connection is lost, and comes back after 5 s
  /hangup"""

DEMOS: dict[str, tuple[str, tuple[str, ...]]] = {
    "call": ("en", (
        "Are you a real person?",
        "Okay, go ahead.",
        "There are four of us.",
        "/cut 1.5 Sorry, five, with my mother.",
        "Why do you want to know that?",
        "The supermarket, mostly.",
        "About a hundred and twenty bucks.",
        "/key 1",
        "Yes, we did.",
        "Can we continue in French?",
        "La viande.",
        "Tous les jours.",
        "Le bœuf, ça a doublé.",
        "En fait, trois jours.",
        "Non, c'est tout.")),
    "outage": ("en", (
        "Yes.",
        "Four.",
        "/down",
        "Well, we mostly go to that big place near the highway.",
        "I mean the one with the parking lot.",
        "/key 1",
        "/key 120#",
        "/key 1",
        "/key 2",
        "/key 7",
        "Beef.")),
    "french": ("fr", (
        "Oui, d'accord.",
        "On est six.",
        "Au marché.",
        "/cough",
        "Environ cinquante dollars.",
        "Plus cher.",
        "Non.",
        "Tous les jours.",
        "C'est le riz.",
        "Non merci.")),
}


# --------------------------------------------------------------------------
# What is shown
# --------------------------------------------------------------------------

class Screen:
    """Prints the conversation, and what it leaves in the database."""

    def __init__(self, call: Call, write: Callable[[str], Any]) -> None:
        self._call, self._write = call, write
        self._start = call.clock.now
        self._cycles = self._events = 0
        self._cuts: set[int] = set()
        self._width = max(60, min(110, shutil.get_terminal_size().columns)) - 1

    def line(self, who: str, text: str, *, at: float | None = None) -> None:
        clock = ""
        if at is not None:
            seconds = max(0, round(at - self._start))
            clock = f"{seconds // 60}:{seconds % 60:02d}"
        head = f"{clock:>5}  {who:<8}"
        text = re.sub(r" (?=[!?:;])", "\u00a0", text)   # French puts a space before these
        self._write(textwrap.fill(text, self._width, initial_indent=head,
                                  subsequent_indent=" " * len(head)) + "\n")

    def note(self, text: str) -> None:
        self.line("", text)

    def caller(self, text: str) -> None:
        self.line("Caller", text, at=self._call.clock.now)

    def update(self) -> None:
        """Everything that has happened since the last time, in this order: what was cut, what was
        recorded, what the app says now."""
        cycles = self._call.caller.cycles
        for n, cycle in enumerate(cycles):
            if cycle.cut_at is not None and n not in self._cuts:
                self._cuts.add(n)
                if n < self._cycles and cycle.played != cycle.text.strip():
                    self.note(f'(they had heard: "{cycle.played}")' if cycle.played
                              else "(they had heard nothing of it)")
        for kind, data in self._call.published[self._events:]:
            if text := self._told(kind, data):
                self.note(text)
        self._events = len(self._call.published)
        for cycle in cycles[self._cycles:]:
            self.line("Ndara", cycle.text.strip(), at=cycle.starts_at)
        self._cycles = len(cycles)

    @staticmethod
    def _told(kind: str, data: dict[str, Any]) -> str | None:
        match kind:
            case "call.consent":
                return f"= consent {'given' if data['granted'] else 'refused'} ({data['method']})"
            case "answer.recorded":
                unit = f" {data['unit']}" if data.get("unit") else ""
                flags = f", {', '.join(data['flags'])}" if data.get("flags") else ""
                return f"= {data['step_id']}: {data['label']}{unit} ({data['method']}{flags})"
            case "answer.corrected":
                more = "".join(f"; {what} {', '.join(data[key])}" for key, what in (
                    ("reopened", "to ask:"), ("dropped", "no longer applies:")) if data.get(key))
                return f"= {data['step_id']}: {data['old_label']} -> {data['new_label']}{more}"
            case "answer.rejected" if data.get("gave_up"):
                return f"= {data['step_id']}: no clear answer, the survey goes on"
            case "answer.rejected":
                return f"= nothing recorded for {data['step_id']}: {data['reason']}"
            case "call.mode" if data["mode"] == "rules":
                return "(the model does not answer: rules and keypad, then it is tried again)"
            case "call.mode":
                return "(the interview goes on with the model)"
            case "call.language":
                return f"(the call goes on in {data['language']})"
            case "call.erased":
                return "= every answer is deleted"
        return None

    def summary(self) -> None:
        call, end = self._call, self._call.end
        ended = call.events("call.ended")
        if end is None or not ended:
            return
        self._write("\n")
        self.line("", f"{end.reason}, {end.disposition}: {ended[0]['answered']} of "
                      f"{ended[0]['total']} questions answered in {end.duration_s:.0f} s.")
        labels = {data["step_id"]: data["label"] for kind, data in call.published
                  if kind in ("answer.recorded", "answer.corrected")}
        for step_id, turn in call.turns().items():         # read back from the database
            said = f'"{turn.raw_text}"' if turn.raw_text else "(keypad)"
            value = labels.get(step_id, "no answer") if turn.code != "__verbatim__" else "in words"
            self._write(f"       {step_id:<16} {value:<24} {said}\n")
        cost = ""
        if isinstance(call.llm, PaidModel):
            gate = CallGate(call.settings, call.store, now=time.time)
            gate.add_usage(call.settings.model, end.usage)
            cost = f", about {gate.spent_today():.2f} USD"
        self.line("", f"Requests to the model: {len(call.llm.requests)}{cost}.")


# --------------------------------------------------------------------------
# The real model
# --------------------------------------------------------------------------

class PaidModel(FakeLLM):
    """The Anthropic API in the place of the script. Real time goes by while it works, so the
    fillers and the response times are those of a real call."""

    TICK_S = 0.02

    def __init__(self, client: Any) -> None:
        super().__init__()
        self._client = client
        self.call: Call | None = None

    async def prewarm(self, request: dict[str, Any]) -> Any:
        return await self._client.prewarm(request)

    @asynccontextmanager
    async def stream(self, request: dict[str, Any]) -> AsyncIterator[Any]:
        if self.model is not None:                     # after /down
            async with super().stream(request) as events:
                yield events
            return
        self.requests.append(copy.deepcopy(request))
        time_goes_by = asyncio.create_task(self._tick())
        try:
            async with self._client.stream(request) as events:
                yield events
        finally:
            time_goes_by.cancel()

    async def _tick(self) -> None:
        before = time.monotonic()
        while self.call is not None:
            await asyncio.sleep(self.TICK_S)
            now = time.monotonic()
            self.call.clock.advance(now - before)      # a sleep can be longer than asked
            before = now
            while (due := self.call.timers.next()) and due[0] <= self.call.clock.now:
                self.call.timers.fire(due[1])


def paid_model(ask: Callable[[str], str]) -> tuple[PaidModel, dict[str, Any]] | None:
    """The client and its settings, once the owner has agreed to pay."""
    from ndara.voice.agent import AnthropicLLM
    from ndara.voice.config import VoiceSettings

    # The settings of the model, and nothing else: a call typed here needs no phone account.
    settings = VoiceSettings.from_env({name: text for name, text in os.environ.items()
                                       if name.startswith(("ANTHROPIC_", "NDARA_VOICE_"))})
    if ask(f"This sends the conversation to the Anthropic API ({settings.model}) and is charged "
           "to the owner of the key, about 0.10 USD per call. Type yes to go on: "
           ).strip().lower() != "yes":
        return None
    kept = ("anthropic_api_key", "model", "effort", "max_tokens", "llm_timeout_s", "fast_path",
            "filler_ms")
    return PaidModel(AnthropicLLM(settings)), {name: getattr(settings, name) for name in kept}


# --------------------------------------------------------------------------
# The conversation
# --------------------------------------------------------------------------

def _seconds(words: str, default: float) -> tuple[float, str]:
    """A number of seconds at the beginning of a command, and the rest."""
    first, _, rest = words.partition(" ")
    with suppress(ValueError):
        return min(600.0, max(0.0, float(first))), rest.strip()
    return default, words


async def act(call: Call, line: str, screen: Screen) -> None:
    """One line: words, or a command."""
    command, _, rest = line.partition(" ")
    rest = rest.strip()
    if not command.startswith("/"):
        await call.listen()
        screen.update()                                # what the timers did in the meantime
        if call.end is None:
            screen.caller(line)
            await call.say_now(line)
    elif command == "/cut":
        after, words = _seconds(rest, 1.5)
        await call.wait(after)
        screen.update()
        screen.caller(f"(over the voice) {words}" if words else "(over the voice)")
        await (call.cut_in(words, after=0) if words else call.cough(after=0))
    elif command == "/cough":
        await call.wait(1.5)
        screen.update()
        screen.caller("(coughs)")
        await call.cough(after=0)
        await call.wait(3)
    elif command == "/key" and rest and set(rest) <= set("0123456789*#"):
        await call.listen()
        screen.update()
        screen.caller(f"(keys {rest})")
        await call.press(rest)
        await call.wait(0 if rest.endswith("#") else call.settings.keypad_pause_ms / 1000 + 0.1)
    elif command == "/wait":
        seconds, _ = _seconds(rest, 8.0)
        await call.listen()
        await call.wait(seconds)
    elif command == "/down":
        call.llm.model = lambda request: LLMError("overloaded")
        screen.note("(the model does not answer any more)")
    elif command == "/up":
        call.llm.model = None if isinstance(call.llm, PaidModel) else OfflineModel(call.q)
        screen.note("(the model answers again)")
    elif command == "/drop":
        seconds, _ = _seconds(rest, 2.0)
        screen.note(f"(the connection is lost for {seconds:g} s)")
        call.socket.lose(1006)
        await call.wait(seconds)
        if call.end is None:
            await call.reconnect()
            await call.wait(1.5)
    elif command == "/hangup":
        screen.caller("(hangs up)")
        call.caller.hang_up()
        await call.wait(20)
    else:
        for text in HELP.splitlines():
            screen._write(text + "\n")
    screen.update()


async def play(lines: Iterable[str], write: Callable[[str], Any], *, language: str = "en",
               with_model: bool = True, paid: tuple[PaidModel, dict[str, Any]] | None = None,
               show_log: bool = False) -> Call:
    """A call where the caller says these lines. Returns it once it is over."""
    llm, settings = paid or (FakeLLM(model=OfflineModel(food_pulse())), {})
    call = Call(llm=llm, language=language, with_model=with_model, **settings)
    if isinstance(llm, PaidModel):
        llm.call, call.patience_s = call, 60.0
    async with call:
        if paid:
            await call.agent.prewarm()
        screen = Screen(call, write)
        screen.update()
        for line in lines:
            if line.strip():
                await act(call, line.strip(), screen)
            if call.end is not None or call.session.phase == "closing":
                break
        if call.end is None and call.session.phase != "closing":
            await act(call, "/hangup", screen)
        await call.finish()                            # they listen to the goodbye
        screen.update()
        screen.summary()
    if show_log:
        for line in call.log.lines:
            write(f"       log: {line}\n")
    return call


def typed(ask: Callable[[str], str]) -> Iterable[str]:
    """What is typed, until the end of the input."""
    prompt = "  you> " if sys.stdin.isatty() else ""
    while True:
        try:
            yield ask(prompt)
        except EOFError:
            return


def main(argv: list[str] | None = None, *, ask: Callable[[str], str] = input,
         write: Callable[[str], Any] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="A phone call typed in the terminal, without a phone, a key or a network.",
        epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lang", choices=("en", "fr"), default="en")
    parser.add_argument("--demo", nargs="?", const="call", choices=sorted(DEMOS),
                        help="play a prepared call instead of asking for lines")
    parser.add_argument("--no-model", action="store_true", help="rules and keypad only")
    parser.add_argument("--real-model", action="store_true",
                        help="use the Anthropic API: costs money")
    parser.add_argument("--log", action="store_true", help="show the log of the server at the end")
    options = parser.parse_args(argv)
    if options.no_model and options.real_model:
        parser.error("--no-model and --real-model do not go together")
    setup_console()
    write = write or sys.stdout.write

    paid = None
    if options.real_model:
        try:
            paid = paid_model(ask)
        except (ValueError, ImportError) as error:     # a bad variable, or no SDK: no value inside
            write(f"cannot start: {error}\n")
            return 2
        except EOFError:
            pass
        if paid is None:
            write("Nothing was sent.\n")
            return 1

    language, lines = DEMOS[options.demo] if options.demo else (options.lang, typed(ask))
    if not options.demo:
        write("Type what the caller says, or /help.\n\n")
    try:
        asyncio.run(play(lines, write, language=language, with_model=not options.no_model,
                         paid=paid, show_log=options.log))
    except KeyboardInterrupt:
        write("\n")
        return 130
    except AssertionError as problems:                 # what the fakes have noticed
        write(f"\nSomething is wrong:\n{problems}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
