"""What every part of the voice line relies on: the messages of ConversationRelay, the settings, and
the rules that all the modules follow."""
from __future__ import annotations

import ast
import json
import random
import sys
import unittest
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from voice_fakes import (  # noqa: E402
    ACCOUNT_SID,
    AUTH_TOKEN,
    CALL_SID,
    CALLER,
    LINE,
    PUBLIC_URL,
    SESSION_SID,
    FakeCaller,
    FakeClock,
    FakeSocket,
    FakeTimers,
    VoiceTestCase,
    make_settings,
)

from ndara.voice import protocol  # noqa: E402
from ndara.voice.config import (  # noqa: E402
    DEFAULT_FRENCH_PREFIXES,
    VoiceSettings,
    default_locales,
)
from ndara.voice.protocol import (  # noqa: E402
    CallerWords,
    Interrupted,
    KeyPress,
    ProtocolError,
    RelayError,
    RelayInfo,
    Setup,
    UnknownMessage,
    parse_inbound,
)
from ndara.voice.types import LLMError, RelayClosed, Usage  # noqa: E402


# --------------------------------------------------------------------------
# From Twilio
# --------------------------------------------------------------------------

SETUP = {"type": "setup", "sessionId": SESSION_SID, "callSid": CALL_SID, "parentCallSid": "",
         "accountSid": ACCOUNT_SID, "from": CALLER, "to": LINE, "forwardedFrom": "",
         "callerName": "", "callType": "PSTN", "callStatus": "RINGING", "direction": "inbound",
         "applicationSid": None, "customParameters": {"token": "one-time"}}


class FromTwilio(unittest.TestCase):
    def read(self, **message: Any) -> Any:
        return parse_inbound(json.dumps(message))

    def test_setup(self):
        self.assertEqual(self.read(**SETUP), Setup(
            SESSION_SID, CALL_SID, ACCOUNT_SID, CALLER, LINE, "inbound", {"token": "one-time"}))

    def test_setup_of_a_reconnection(self):
        setup = self.read(**SETUP, connectionType="reconnect", reconnectAttempt=2)
        self.assertEqual((setup.reconnect, setup.attempt), (True, 2))
        setup = self.read(**SETUP, connectionType="new")
        self.assertEqual((setup.reconnect, setup.attempt), (False, 0))

    def test_setup_can_be_logged(self):
        shown = repr(self.read(**SETUP))
        for private in (CALLER, LINE, CALL_SID, SESSION_SID, ACCOUNT_SID, "one-time"):
            self.assertNotIn(private, shown)

    def test_the_words_of_the_caller(self):
        self.assertEqual(self.read(type="prompt", voicePrompt="Four.", lang="en-US", last=True,
                                   turnState="end"), CallerWords("Four.", "en-US", True, "end"))
        # Without partial prompts, `last` may be absent: the words are complete.
        self.assertEqual(self.read(type="prompt", voicePrompt="Four."),
                         CallerWords("Four.", "", True, None))
        self.assertFalse(self.read(type="prompt", voicePrompt="Fo", last=False).final)

    def test_keys(self):
        for key in "0123456789*#":
            self.assertEqual(self.read(type="dtmf", digit=key), KeyPress(key))
        self.assertEqual(self.read(type="dtmf", digit="a"), KeyPress("A"))

    def test_an_interruption(self):
        self.assertEqual(self.read(type="interrupt", utteranceUntilInterrupt="How many",
                                   durationUntilInterruptMs=460), Interrupted("How many", 460))
        self.assertEqual(self.read(type="interrupt"), Interrupted(None, None))

    def test_an_error_and_its_code(self):
        self.assertEqual(self.read(type="error", description="64107: Invalid message received"),
                         RelayError("64107: Invalid message received", 64107))
        self.assertEqual(self.read(type="error", description="Invalid message").code, None)
        self.assertEqual(self.read(type="error"), RelayError("", None))

    def test_events_and_new_messages(self):
        self.assertEqual(self.read(type="info", name="agentSpeaking", value="on"),
                         RelayInfo("agentSpeaking", "on"))
        self.assertEqual(self.read(type="something-new", a=1), UnknownMessage("something-new"))

    def test_optional_fields_of_another_type_are_left_out(self):
        self.assertEqual(self.read(type="prompt", voicePrompt="Four.", lang=7, turnState={"a": 1}),
                         CallerWords("Four.", "", True, None))
        self.assertEqual(self.read(type="interrupt", utteranceUntilInterrupt=["How"],
                                   durationUntilInterruptMs="460"), Interrupted(None, None))

    def test_what_cannot_be_read(self):
        cases = {"not JSON": ["", "hello", "{", "[" * 100_000],
                 "not a JSON object": ["[]", "3", '"text"', "null"],
                 "missing field: type": ["{}", '{"type": 3}', '{"type": ""}'],
                 "missing field: voicePrompt": ['{"type": "prompt", "last": true}'],
                 "missing field: digit": ['{"type": "dtmf"}', '{"type": "dtmf", "digit": 4}'],
                 "unknown key": ['{"type": "dtmf", "digit": "12"}', '{"type": "dtmf", "digit": ""}',
                                 '{"type": "dtmf", "digit": "x"}'],
                 "missing field: callSid": [json.dumps({**SETUP, "callSid": None})]}
        for reason, frames in cases.items():
            for frame in frames:
                with self.subTest(frame[:40]), self.assertRaises(ProtocolError) as caught:
                    parse_inbound(frame)
                self.assertEqual(str(caught.exception), reason)

    def test_the_reason_never_repeats_the_content(self):
        for frame in ("my number is " + CALLER, json.dumps({"type": "dtmf", "digit": CALLER}),
                      json.dumps([CALLER])):
            with self.assertRaises(ProtocolError) as caught:
                parse_inbound(frame)
            self.assertNotIn(CALLER, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__
                            or caught.exception.__context__ is None)

    def test_any_other_value_gives_a_message_or_a_protocol_error(self):
        """A frame that raised something else would silently stop the reading of the socket."""
        values = ["null", "true", "-1", "1e999", "-Infinity", "NaN", "1e308", "0.5", '""', '"4"',
                  '"\\ud800"', "[]", "{}", '[{"a": null}]', '{"token": {"a": 1}}', "9" * 400]
        fields = {"setup": list(SETUP)[1:] + ["connectionType", "reconnectAttempt"],
                  "prompt": ["voicePrompt", "lang", "last", "turnState"], "dtmf": ["digit"],
                  "interrupt": ["utteranceUntilInterrupt", "durationUntilInterruptMs"],
                  "info": ["name", "value"], "error": ["description"]}
        whole = {"setup": SETUP, "prompt": {"type": "prompt", "voicePrompt": "Four."},
                 "dtmf": {"type": "dtmf", "digit": "4"}}
        for kind, names in fields.items():
            for name in names:
                for value in values:
                    others = {k: v for k, v in whole.get(kind, {"type": kind}).items() if k != name}
                    frame = json.dumps(others)[:-1] + f', "{name}": {value}}}'
                    with self.subTest(frame[-60:]):
                        try:
                            repr(parse_inbound(frame))
                        except ProtocolError:
                            pass


class ToTwilio(VoiceTestCase):
    def test_text(self):
        self.assertEqual(protocol.text_message("Hello.", last=True),
                         {"type": "text", "token": "Hello.", "last": True})
        self.assertEqual(protocol.text_message("Bonjour.", last=False, interruptible=False,
                                               preemptible=True, lang="fr-FR"),
                         {"type": "text", "token": "Bonjour.", "last": False,
                          "interruptible": False, "preemptible": True, "lang": "fr-FR"})

    def test_the_other_messages(self):
        self.assertEqual(protocol.language_message("fr-FR"), {
            "type": "language", "ttsLanguage": "fr-FR", "transcriptionLanguage": "fr-FR"})
        self.assertEqual(protocol.language_message("fr-FR", hints="riz")["hints"], "riz")
        self.assertEqual(protocol.config_message({"ignoreBackchannel": True}),
                         {"type": "config", "session": {"ignoreBackchannel": True}})
        with self.assertRaises(ValueError):
            protocol.config_message({})

    def test_the_end_carries_text(self):
        message = protocol.end_message({"reason": "completed", "language": "fr"})
        self.assertEqual(json.loads(message["handoffData"]),
                         {"reason": "completed", "language": "fr"})
        self.assertEqual(protocol.end_message({}), {"type": "end"})

    async def test_the_fake_twilio_accepts_all_of_them(self):
        caller = FakeCaller(FakeSocket(), FakeClock())
        for message in (protocol.text_message("Hello. ", last=False, interruptible=True,
                                              preemptible=False, lang="en-US"),
                        protocol.text_message("Goodbye.", last=True),
                        protocol.language_message("fr-FR", hints="riz"),
                        protocol.config_message({"ignoreBackchannel": True})):
            await caller.socket.send(message)
        caller.clock.advance(5)
        await caller.socket.send(protocol.end_message({"reason": "completed"}))
        self.assertEqual(caller.problems, [])
        self.assertEqual((caller.cycles[0].text, caller.language, caller.ignores_okay,
                          caller.goodbye), ("Hello. Goodbye.", "fr-FR", True,
                                            {"reason": "completed"}))


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

class Recorder(Mapping[str, str]):
    """An environment that remembers what was asked for."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self.values, self.asked = dict(values), set()

    def get(self, name: str, default: Any = None) -> Any:
        self.asked.add(name)
        return self.values.get(name, default)

    def __getitem__(self, name: str) -> str:
        self.asked.add(name)
        return self.values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.values)

    def __len__(self) -> int:
        return len(self.values)


GOOD = {
    # Variable: text, attribute, value.
    "NDARA_PUBLIC_URL": ("https://calls.example.test/", "public_url", "https://calls.example.test"),
    "TWILIO_ACCOUNT_SID": (ACCOUNT_SID, "account_sid", ACCOUNT_SID),
    "TWILIO_AUTH_TOKEN": (AUTH_TOKEN, "auth_token", AUTH_TOKEN),
    "ANTHROPIC_API_KEY": ("test-key", "anthropic_api_key", "test-key"),
    "NDARA_SALT": ("test-salt", "salt", "test-salt"),
    "NDARA_ADMIN_TOKEN": ("a-long-test-token-0001", "admin_token", "a-long-test-token-0001"),
    "HOST": ("127.0.0.1", "host", "127.0.0.1"),
    "PORT": ("8080", "port", 8080),
    "NDARA_VOICE_ENABLED": ("0", "enabled", False),
    "NDARA_VOICE_MODEL": ("claude-sonnet-5-6", "model", "claude-sonnet-5-6"),
    "NDARA_VOICE_EFFORT": ("Medium", "effort", "medium"),
    "NDARA_VOICE_MAX_TOKENS": ("2000", "max_tokens", 2000),
    "NDARA_VOICE_LLM_TIMEOUT_S": ("4.5", "llm_timeout_s", 4.5),
    "NDARA_VOICE_LLM_TOTAL_S": ("12", "llm_total_s", 12.0),
    "NDARA_VOICE_FAST_PATH": ("exact", "fast_path", "exact"),
    "NDARA_VOICE_FILLER_MS": ("0", "filler_ms", 0),
    "NDARA_VOICE_QUESTIONNAIRE": ("other.json", "questionnaire_path", "other.json"),
    "NDARA_VOICE_DEFAULT_LANG": ("FR", "default_language", "fr"),
    "NDARA_VOICE_FR_PREFIXES": (" +33, +237 ,", "french_prefixes", ("+33", "+237")),
    "NDARA_VOICE_TTS_EN": ("a-voice", "locales", None),
    "NDARA_VOICE_TTS_FR": ("une-voix", "locales", None),
    "NDARA_VOICE_STT_MODEL": ("nova-9", "locales", None),
    "NDARA_VOICE_PACE_EN": ("16.5", "paces", {"en": 16.5, "fr": 15.0}),
    "NDARA_VOICE_PACE_FR": ("15", "paces", {"en": 16.5, "fr": 15.0}),
    "NDARA_VOICE_TURN_MIN_SILENCE_MS": ("400", "turn_min_silence_ms", 400),
    "NDARA_VOICE_SPEECH_TIMEOUT_MS": ("1500", "speech_timeout_ms", 1500),
    "NDARA_VOICE_ECHO_FILTER": ("off", "echo_filter", False),
    "NDARA_VOICE_SILENCE_S": ("9", "silence_s", 9.0),
    "NDARA_VOICE_KEYPAD_PAUSE_MS": ("3000", "keypad_pause_ms", 3000),
    "NDARA_VOICE_WRAP_UP": ("no", "wrap_up", False),
    "NDARA_VOICE_MAX_CALL_S": ("300", "max_call_s", 300),
    "NDARA_VOICE_MAX_CONCURRENT": ("2", "max_concurrent", 2),
    "NDARA_VOICE_CALLS_PER_NUMBER_HOUR": ("4", "calls_per_number_hour", 4),
    "NDARA_VOICE_CALLS_PER_NUMBER_DAY": ("9", "calls_per_number_day", 9),
    "NDARA_VOICE_CALLS_PER_DAY": ("0", "calls_per_day", 0),
    "NDARA_VOICE_DAILY_BUDGET_USD": ("2.5", "daily_budget_usd", 2.5),
    "NDARA_VOICE_DEMO": ("false", "demo", False),
    "NDARA_VOICE_PUBLIC_WORDS": ("False", "public_words", False),
    "NDARA_VOICE_PHONE_DISPLAY": ("+1 202 555 0199", "phone_display", "+1 202 555 0199"),
    "NDARA_VOICE_CONTACT": ("owner@example.test", "contact", "owner@example.test"),
    "NDARA_VOICE_DB": ("calls.db", "db_path", "calls.db"),
}

BAD = {
    "NDARA_PUBLIC_URL": ("http://calls.example.test", "calls.example.test", "https://",
                         "https://x.example.test/path", "https://x.example.test?a=1",
                         "https://me:secret@x.example.test", "https://x.example.test:port",
                         "https://[x"),
    "TWILIO_ACCOUNT_SID": ("SK0000",),
    "NDARA_ADMIN_TOKEN": ("short-password1",),
    "PORT": ("0", "65536", "web", "80.5"),
    "NDARA_VOICE_ENABLED": ("2", "perhaps"),
    "NDARA_VOICE_EFFORT": ("extreme",),
    "NDARA_VOICE_MAX_TOKENS": ("100", "1e4"),
    "NDARA_VOICE_LLM_TIMEOUT_S": ("0", "nan", "inf", "soon"),
    "NDARA_VOICE_LLM_TOTAL_S": ("5", "0", "121"),    # not less than the wait for one sign of life
    "NDARA_VOICE_FAST_PATH": ("fast",),
    "NDARA_VOICE_FILLER_MS": ("-1",),
    "NDARA_VOICE_DEFAULT_LANG": ("es",),
    "NDARA_VOICE_FR_PREFIXES": ("33", "+33 +237", "+"),
    "NDARA_VOICE_PACE_EN": ("7", "31", "fast"),
    "NDARA_VOICE_PACE_FR": ("7", "31"),
    "NDARA_VOICE_TURN_MIN_SILENCE_MS": ("5",),
    "NDARA_VOICE_SPEECH_TIMEOUT_MS": ("599", "9000"),
    "NDARA_VOICE_SILENCE_S": ("1",),
    "NDARA_VOICE_KEYPAD_PAUSE_MS": ("10",),
    "NDARA_VOICE_MAX_CALL_S": ("60",),           # the warning alone comes 45 s before the end
    "NDARA_VOICE_MAX_CONCURRENT": ("0",),
    "NDARA_VOICE_CALLS_PER_NUMBER_HOUR": ("0",),
    "NDARA_VOICE_CALLS_PER_NUMBER_DAY": ("many",),
    "NDARA_VOICE_CALLS_PER_DAY": ("-1",),
    "NDARA_VOICE_DAILY_BUDGET_USD": ("-1", "NaN", "ten"),
}


class Settings(unittest.TestCase):
    def test_nothing_set(self):
        settings = VoiceSettings.from_env({})
        self.assertEqual(settings, VoiceSettings(public_url="", account_sid="", auth_token="",
                                                 french_prefixes=DEFAULT_FRENCH_PREFIXES))
        # The figures of the design (sections 6, 15, 18 and 19).
        self.assertEqual(
            (settings.model, settings.effort, settings.turn_min_silence_ms,
             settings.speech_timeout_ms, settings.silence_s, settings.max_call_s,
             settings.max_concurrent, settings.calls_per_number_hour,
             settings.calls_per_number_day, settings.calls_per_day, settings.daily_budget_usd),
            ("claude-opus-5-6", "low", 300, 2000, 7.0, 420, 3, 5, 6, 60, 10.0))

    def test_an_empty_value_is_the_default(self):
        self.assertEqual(VoiceSettings.from_env({name: "  " for name in GOOD}),
                         VoiceSettings.from_env({}))

    def test_every_variable_is_read(self):
        env = Recorder({name: text for name, (text, _, _) in GOOD.items()})
        settings = VoiceSettings.from_env(env)
        for name, (_, attribute, value) in GOOD.items():
            if value is not None:
                with self.subTest(name):
                    self.assertEqual(getattr(settings, attribute), value)
        self.assertEqual(settings.locales, default_locales(
            voices={"en": "a-voice", "fr": "une-voix"}, speech_model="nova-9"))
        self.assertEqual(env.asked, set(GOOD))         # a new variable belongs to this table too
        self.assertEqual(settings.problems(), [p for p in settings.problems() if not p.blocking])

    def test_a_bad_value_stops_the_start_and_is_not_shown(self):
        for name, values in BAD.items():
            for value in values:
                with self.subTest(name, value=value), self.assertRaises(ValueError) as caught:
                    VoiceSettings.from_env({name: value})
                self.assertIn(name, str(caught.exception))
                if len(value) > 3:
                    self.assertNotIn(value, str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)

    def test_a_secret_in_the_wrong_place_is_not_shown(self):
        secret = "not-a-real-secret-0123456789"
        for name in ({*BAD, "NDARA_VOICE_PUBLIC_WORDS", "NDARA_VOICE_ECHO_FILTER"}
                     - {"NDARA_ADMIN_TOKEN"}):             # the right place for any secret
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                VoiceSettings.from_env({name: secret})
            self.assertNotIn(secret, str(caught.exception))

    def test_the_two_waits_go_together(self):
        with self.assertRaises(ValueError) as caught:
            VoiceSettings.from_env({"NDARA_VOICE_TURN_MIN_SILENCE_MS": "1000",
                                    "NDARA_VOICE_SPEECH_TIMEOUT_MS": "1299"})
        self.assertIn("NDARA_VOICE_SPEECH_TIMEOUT_MS", str(caught.exception))
        settings = VoiceSettings.from_env({"NDARA_VOICE_TURN_MIN_SILENCE_MS": "1000",
                                           "NDARA_VOICE_SPEECH_TIMEOUT_MS": "1300"})
        self.assertEqual(settings.speech_timeout_ms, 1300)

    def test_yes_and_no_in_every_form(self):
        for words, value in (("1 true Yes ON", True), ("0 false No OFF", False)):
            for word in words.split():
                with self.subTest(word):
                    settings = VoiceSettings.from_env({"NDARA_VOICE_DEMO": word})
                    self.assertIs(settings.demo, value)

    def test_the_ends_of_a_range_are_allowed(self):
        for name, attribute, ends in (("PORT", "port", (1, 65535)),
                                      ("NDARA_VOICE_SILENCE_S", "silence_s", (3, 60)),
                                      ("NDARA_VOICE_MAX_CALL_S", "max_call_s", (90, 3600))):
            for value in ends:
                with self.subTest(name, value=value):
                    settings = VoiceSettings.from_env({name: str(value)})
                    self.assertEqual(getattr(settings, attribute), value)

    def test_secrets_are_not_printed(self):
        shown = repr(make_settings(anthropic_api_key="test-key", admin_token="test-token"))
        for secret in (AUTH_TOKEN, "test-key", "test-salt", "test-token"):
            self.assertNotIn(secret, shown)

    def test_what_is_missing(self):
        problems = VoiceSettings.from_env({}).problems()
        blocking = " ".join(p.message for p in problems if p.blocking)
        for name in ("NDARA_PUBLIC_URL", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"):
            self.assertIn(name, blocking)
        self.assertIn("NDARA_SALT", blocking)              # a hash without a salt hides nothing
        others = " ".join(p.message for p in problems if not p.blocking)
        self.assertIn("ANTHROPIC_API_KEY", others)
        self.assertIn("NDARA_ADMIN_TOKEN", others)
        secrets = {"anthropic_api_key": "test-key", "admin_token": "a-long-test-token-0001"}
        self.assertEqual(make_settings(**secrets).problems(), [])
        closed, = make_settings(**secrets, enabled=False).problems()
        self.assertEqual((closed.blocking, "NDARA_VOICE_ENABLED" in closed.message), (False, True))

    def test_addresses(self):
        for url in (PUBLIC_URL, PUBLIC_URL + "/"):
            settings = make_settings(public_url=url)
            self.assertEqual(settings.webhook_url("/voice/ended"), PUBLIC_URL + "/voice/ended")
            self.assertEqual(settings.socket_url(), "wss://voice.example.test/voice/relay")
        settings = VoiceSettings.from_env({"NDARA_PUBLIC_URL": "https://x.example.test:8443"})
        self.assertEqual(settings.socket_url(), "wss://x.example.test:8443/voice/relay")

    def test_the_language_of_a_caller(self):
        settings = VoiceSettings.from_env({})
        for number, lang in {"+237600000000": "fr", "+33100000000": "fr", "+12025550123": "en",
                             "+23400000000": "en", "": "en", "anonymous": "en"}.items():
            with self.subTest(number):
                self.assertEqual(settings.language_for(number), lang)
        settings = VoiceSettings.from_env({"NDARA_VOICE_DEFAULT_LANG": "fr"})
        self.assertEqual(settings.language_for("+12025550123"), "fr")


class TheExampleFile(unittest.TestCase):
    def test_it_lists_every_variable_and_no_value(self):
        lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        listed = dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")
        self.assertEqual({name for name in listed if name.startswith("NDARA_VOICE_")},
                         {name for name in GOOD if name.startswith("NDARA_VOICE_")})
        for name in GOOD:
            with self.subTest(name):
                if name in ("HOST", "PORT"):           # set by the host, explained in a comment
                    self.assertTrue(any(name in line for line in lines))
                else:
                    self.assertEqual(listed[name], "")


# --------------------------------------------------------------------------
# Types
# --------------------------------------------------------------------------

class Types(unittest.TestCase):
    def test_usage_adds_up(self):
        self.assertEqual(sum([Usage(1, 2, 3, 4), Usage(10, 20, 30, 40)], Usage()),
                         Usage(11, 22, 33, 44))

    def test_errors_say_why(self):
        self.assertEqual(LLMError("overloaded", "529").reason, "overloaded")
        self.assertEqual(RelayClosed(1006).code, 1006)


# --------------------------------------------------------------------------
# Rules for every module
# --------------------------------------------------------------------------

class Modules(unittest.TestCase):
    PACKAGES = {"agent.py": {"anthropic", "httpx2"},       # the second one comes with the SDK
                "app.py": {"starlette"}, "__main__.py": {"uvicorn"}}

    @classmethod
    def setUpClass(cls):
        files = sorted((ROOT / "ndara" / "voice").glob("*.py"))
        cls.trees = {f.name: ast.parse(f.read_text(encoding="utf-8")) for f in files}

    def imports(self, tree: ast.AST) -> Iterator[str]:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                yield from (alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                yield (node.module or "").split(".")[0]

    def test_only_three_modules_need_packages(self):
        self.assertGreater(len(self.trees), 15)
        for name, tree in self.trees.items():
            with self.subTest(name):
                outside = set(self.imports(tree)) - set(sys.stdlib_module_names)
                self.assertEqual(outside, self.PACKAGES.get(name, set()))

    def test_the_sdk_is_only_loaded_when_a_client_is_made(self):
        top = {name for node in self.trees["agent.py"].body for name in self.imports(node)
               if isinstance(node, (ast.Import, ast.ImportFrom))}
        self.assertNotIn("anthropic", top)

    def test_only_the_entry_point_reads_the_environment(self):
        """Everything else gets its settings from `VoiceSettings.from_env`."""
        for name, tree in self.trees.items():
            with self.subTest(name):
                used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
                read = used & {"environ", "getenv", "environb"}
                self.assertEqual(read, {"environ"} if name == "__main__.py" else set())

    def test_nothing_is_printed(self):
        """What is worth saying goes to the log, which is checked for personal data."""
        for name, tree in self.trees.items():
            with self.subTest(name):
                calls = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call)
                         and isinstance(n.func, ast.Name) and n.func.id == "print"]
                self.assertEqual(calls, [])


# --------------------------------------------------------------------------
# The fakes
# --------------------------------------------------------------------------

class TheFakes(VoiceTestCase):
    """The other tests trust them to see a mistake."""

    def setUp(self):
        self.clock = FakeClock()
        self.socket = FakeSocket()
        self.caller = FakeCaller(self.socket, self.clock, speed=10)

    async def test_bad_messages_are_seen(self):
        hello = protocol.text_message("Hello.", last=True)
        cases = {"unknown message type hello": [{"type": "hello"}],
                 "missing ['last']": [{"type": "text", "token": "Hi."}],
                 "undocumented ['voice']": [{**hello, "voice": "x"}],
                 "not speakable": [{**hello, "token": "**Hello**"}],
                 "an empty text": [{**hello, "token": " "}],
                 "flags on a later piece": [{**hello, "last": False}, {**hello, "lang": "fr-FR"}],
                 "in the middle of a sentence": [hello, protocol.end_message({})]}
        for problem, messages in cases.items():
            with self.subTest(problem):
                caller = FakeCaller(FakeSocket(), self.clock)
                for message in messages:
                    await caller.socket.send(message)
                self.assertEqual(len(caller.problems), 1, caller.problems)
                self.assertIn(problem, caller.problems[0])

    async def test_the_voice_takes_time_and_can_be_cut(self):
        await self.socket.send(protocol.text_message("One two three four five.", last=True))
        await self.socket.send(protocol.text_message("Six seven.", last=True))
        self.assertEqual(self.caller.ends_at(), self.clock.now + 3.4)
        self.clock.advance(1.0)
        self.caller.say("Stop.")
        self.assertIsNone(self.caller.ends_at())
        self.assertEqual([c.played for c in self.caller.cycles], ["One two", ""])
        cut, words = [parse_inbound(await self.socket.receive()) for _ in range(2)]
        self.assertEqual((cut, words.text), (Interrupted("One two", 1000), "Stop."))

    async def test_a_sentence_that_cannot_be_interrupted(self):
        await self.socket.send(protocol.text_message("One two three.", last=True,
                                                     interruptible=False))
        self.clock.advance(0.5)
        self.caller.say("Stop.")
        self.assertIsNotNone(self.caller.playing())
        self.assertIsInstance(parse_inbound(await self.socket.receive()), CallerWords)

    async def test_the_next_sentence_replaces_one_that_can_wait(self):
        await self.socket.send(protocol.text_message("One moment.", last=True, preemptible=True))
        self.clock.advance(0.5)
        await self.socket.send(protocol.text_message("Thank you.", last=True))
        self.assertEqual(self.caller.playing().text, "Thank you.")

    async def test_a_lost_socket(self):
        self.socket.put({"type": "dtmf", "digit": "1"})
        self.socket.lose(1006)
        self.assertEqual(parse_inbound(await self.socket.receive()), KeyPress("1"))
        with self.assertRaises(RelayClosed):
            await self.socket.receive()
        with self.assertRaises(RelayClosed):
            await self.socket.send(protocol.text_message("Hello.", last=True))

    def test_timers_ring_in_order(self):
        rung = []
        timers = FakeTimers(self.clock)(rung.append)
        for name in random.Random(1).sample(["b", "a", "c"], 3):
            timers.start(name, {"a": 1, "b": 2, "c": 3}[name])
        timers.cancel("b")
        timers.start("c", 0.5)
        while (due := timers.next()) is not None:
            timers.fire(due[1])
        self.assertEqual([event.name for event in rung], ["c", "a"])


if __name__ == "__main__":
    unittest.main()
