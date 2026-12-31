"""Settings of the voice line (design, section 19).

`VoiceSettings.from_env` is the only reader of the environment. An invalid value stops the
start with the name of the variable, never its content: these messages end up in host logs,
and a value may be a secret pasted into the wrong place.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from .types import Lang

SOCKET_PATH = "/voice/relay"

DEFAULT_MODEL = "claude-opus-5-6"
DEFAULT_QUESTIONNAIRE = "data/questionnaires/voice/food_pulse.json"
DEFAULT_DB = "data/voice.db"
DEFAULT_STT_MODEL = "nova-3-general"
# The last part is stability_similarity: a lower stability gives a livelier voice.
DEFAULT_VOICES = {"en": "UgBBYS2sOqTuMpoF3BR0-v4-0.4_0.8",
                  "fr": "a5n9pJUnAhX4fn7lx3uo-v4-0.4_0.8"}
LANGUAGE_CODES = {"en": "en-US", "fr": "fr-FR"}
DEFAULT_FRENCH_PREFIXES = ("+33", "+221", "+223", "+224", "+225", "+226", "+227", "+228",
                           "+229", "+235", "+236", "+237", "+241", "+242", "+243")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_PACES = {"en": 14.0, "fr": 14.0}
"""Characters the voice reads in a second. An assumption until the first live call: the log then
gives the real pace of each language (section 12.4)."""

SHORTEST_ADMIN_TOKEN = 16
"""Characters. The address that checks it is public, so it must not be a word one can guess."""

WARNING_BEFORE_END_S = 45
"""The caller is told this long before the time limit (section 15)."""


@dataclass(frozen=True)
class Locale:
    """How Twilio speaks and listens in one language."""

    code: str                            # en-US, fr-FR
    tts_provider: str
    voice: str
    stt_provider: str
    speech_model: str


def default_locales(*, voices: Mapping[str, str] | None = None,
                    speech_model: str = DEFAULT_STT_MODEL) -> dict[str, Locale]:
    chosen = {**DEFAULT_VOICES, **(voices or {})}
    return {lang: Locale(code=code, tts_provider="ElevenLabs", voice=chosen[lang],
                         stt_provider="Deepgram", speech_model=speech_model)
            for lang, code in LANGUAGE_CODES.items()}


@dataclass(frozen=True)
class Problem:
    blocking: bool
    message: str                         # names a variable, never a value


@dataclass(frozen=True)
class VoiceSettings:
    public_url: str
    account_sid: str
    auth_token: str = field(repr=False)
    anthropic_api_key: str = field(default="", repr=False)
    salt: str = field(default="", repr=False)
    admin_token: str = field(default="", repr=False)
    host: str = "0.0.0.0"
    port: int = 7860
    enabled: bool = True
    model: str = DEFAULT_MODEL
    effort: str = "low"
    max_tokens: int = 1500
    llm_timeout_s: float = 6.0           # without any sign of life from the model
    llm_total_s: float = 10.0            # for one request, however alive it is
    fast_path: Literal["off", "exact"] = "off"
    filler_ms: int = 1800
    questionnaire_path: str = DEFAULT_QUESTIONNAIRE
    default_language: Lang = "en"
    french_prefixes: tuple[str, ...] = ()
    locales: Mapping[str, Locale] = field(default_factory=default_locales)   # keys: "en", "fr"
    paces: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_PACES))
    turn_min_silence_ms: int = 300
    speech_timeout_ms: int = 2000
    echo_filter: bool = True
    silence_s: float = 7.0
    keypad_pause_ms: int = 2500
    wrap_up: bool = True
    max_call_s: int = 420
    max_concurrent: int = 3
    calls_per_number_hour: int = 5
    calls_per_number_day: int = 6
    calls_per_day: int = 60
    daily_budget_usd: float = 10.0
    demo: bool = True
    public_words: bool = True
    phone_display: str = ""
    contact: str = ""                    # how to reach the owner of the line, for the page
    db_path: str = DEFAULT_DB

    # ---------- reading ----------

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> VoiceSettings:
        """Settings from the variables of section 19. ValueError names the bad variable."""
        read = _Reader(env)
        turn_min_silence = read.integer("NDARA_VOICE_TURN_MIN_SILENCE_MS", 300, 100, 2000)
        speech_timeout = read.integer("NDARA_VOICE_SPEECH_TIMEOUT_MS", 2000, 600, 5000)
        if speech_timeout < turn_min_silence + 300:
            raise ValueError("NDARA_VOICE_SPEECH_TIMEOUT_MS must be at least 300 more than "
                             "NDARA_VOICE_TURN_MIN_SILENCE_MS")
        account_sid = read.text("TWILIO_ACCOUNT_SID")
        if account_sid and not account_sid.startswith("AC"):
            raise ValueError("TWILIO_ACCOUNT_SID must be an account SID (it starts with AC)")
        llm_timeout = read.number("NDARA_VOICE_LLM_TIMEOUT_S", 6.0, 1, 60)
        llm_total = read.number("NDARA_VOICE_LLM_TOTAL_S", max(10.0, llm_timeout), 1, 120)
        if llm_total < llm_timeout:
            raise ValueError("NDARA_VOICE_LLM_TOTAL_S must not be below "
                             "NDARA_VOICE_LLM_TIMEOUT_S")
        admin_token = read.text("NDARA_ADMIN_TOKEN")
        if admin_token and len(admin_token) < SHORTEST_ADMIN_TOKEN:
            raise ValueError(f"NDARA_ADMIN_TOKEN must have at least {SHORTEST_ADMIN_TOKEN} "
                             "characters")
        voices = {"en": read.text("NDARA_VOICE_TTS_EN", DEFAULT_VOICES["en"]),
                  "fr": read.text("NDARA_VOICE_TTS_FR", DEFAULT_VOICES["fr"])}
        language = read.choice("NDARA_VOICE_DEFAULT_LANG", "en", ("en", "fr"))
        fast_path = read.choice("NDARA_VOICE_FAST_PATH", "off", ("off", "exact"))
        return cls(
            public_url=read.public_url("NDARA_PUBLIC_URL"),
            account_sid=account_sid,
            auth_token=read.text("TWILIO_AUTH_TOKEN"),
            anthropic_api_key=read.text("ANTHROPIC_API_KEY"),
            salt=read.text("NDARA_SALT"),
            admin_token=admin_token,
            host=read.text("HOST", "0.0.0.0"),
            port=read.integer("PORT", 7860, 1, 65535),
            enabled=read.flag("NDARA_VOICE_ENABLED", True),
            model=read.text("NDARA_VOICE_MODEL", DEFAULT_MODEL),
            effort=read.choice("NDARA_VOICE_EFFORT", "low", EFFORTS),
            max_tokens=read.integer("NDARA_VOICE_MAX_TOKENS", 1500, 256, 16000),
            llm_timeout_s=llm_timeout,
            llm_total_s=llm_total,
            fast_path="exact" if fast_path == "exact" else "off",
            filler_ms=read.integer("NDARA_VOICE_FILLER_MS", 1800, 0, 10000),
            questionnaire_path=read.text("NDARA_VOICE_QUESTIONNAIRE", DEFAULT_QUESTIONNAIRE),
            default_language="fr" if language == "fr" else "en",
            french_prefixes=read.prefixes("NDARA_VOICE_FR_PREFIXES", DEFAULT_FRENCH_PREFIXES),
            locales=default_locales(
                voices=voices,
                speech_model=read.text("NDARA_VOICE_STT_MODEL", DEFAULT_STT_MODEL)),
            paces={"en": read.number("NDARA_VOICE_PACE_EN", DEFAULT_PACES["en"], 8, 30),
                   "fr": read.number("NDARA_VOICE_PACE_FR", DEFAULT_PACES["fr"], 8, 30)},
            turn_min_silence_ms=turn_min_silence,
            speech_timeout_ms=speech_timeout,
            echo_filter=read.flag("NDARA_VOICE_ECHO_FILTER", True),
            silence_s=read.number("NDARA_VOICE_SILENCE_S", 7.0, 3, 60),
            keypad_pause_ms=read.integer("NDARA_VOICE_KEYPAD_PAUSE_MS", 2500, 500, 10000),
            wrap_up=read.flag("NDARA_VOICE_WRAP_UP", True),
            max_call_s=read.integer("NDARA_VOICE_MAX_CALL_S", 420,
                                    2 * WARNING_BEFORE_END_S, 3600),
            max_concurrent=read.integer("NDARA_VOICE_MAX_CONCURRENT", 3, 1, 50),
            calls_per_number_hour=read.integer("NDARA_VOICE_CALLS_PER_NUMBER_HOUR", 5, 1, 1000),
            calls_per_number_day=read.integer("NDARA_VOICE_CALLS_PER_NUMBER_DAY", 6, 1, 1000),
            calls_per_day=read.integer("NDARA_VOICE_CALLS_PER_DAY", 60, 0, 100000),
            daily_budget_usd=read.number("NDARA_VOICE_DAILY_BUDGET_USD", 10.0, 0, 10000),
            demo=read.flag("NDARA_VOICE_DEMO", True),
            public_words=read.flag("NDARA_VOICE_PUBLIC_WORDS", True),
            phone_display=read.text("NDARA_VOICE_PHONE_DISPLAY"),
            contact=read.text("NDARA_VOICE_CONTACT"),
            db_path=read.text("NDARA_VOICE_DB", DEFAULT_DB),
        )

    def problems(self) -> list[Problem]:
        """What is missing. A blocking problem closes the phone routes, not the live page."""
        found: list[Problem] = []
        for value, name in ((self.public_url, "NDARA_PUBLIC_URL"),
                            (self.account_sid, "TWILIO_ACCOUNT_SID"),
                            (self.auth_token, "TWILIO_AUTH_TOKEN")):
            if not value:
                found.append(Problem(True, f"{name} is empty: the phone line stays closed."))
        if not self.salt:
            found.append(Problem(True, "NDARA_SALT is empty: a phone number could be found again "
                                       "from its hash, so the phone line stays closed. Any long "
                                       "random text will do."))
        if not self.anthropic_api_key:
            found.append(Problem(False, "ANTHROPIC_API_KEY is empty: the SDK looks for another "
                                        "sign-in. Without one, calls run on rules and keypad."))
        if not self.admin_token:
            found.append(Problem(False, "NDARA_ADMIN_TOKEN is empty: once a caller has hung up, "
                                        "nobody can take the call off the public page, nor let "
                                        "the results quote it."))
        if not self.enabled:
            found.append(Problem(False, "NDARA_VOICE_ENABLED is off: calls are rejected, and "
                                        "callers get a busy tone."))
        return found

    # ---------- addresses and languages ----------

    def webhook_url(self, path: str) -> str:
        """The address Twilio calls, exactly as it signs it."""
        return self.public_url.rstrip("/") + path

    def socket_url(self) -> str:
        """wss://HOST/voice/relay, exactly as written in the TwiML."""
        return "wss://" + self.public_url.rstrip("/").split("://", 1)[-1] + SOCKET_PATH

    def language_for(self, number: str) -> Lang:
        """Start language, from the country prefix of the caller's number."""
        if number and any(number.startswith(prefix) for prefix in self.french_prefixes):
            return "fr"
        return self.default_language


class _Reader:
    """Reads one variable at a time. Errors name the variable and never show its value."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env

    def text(self, name: str, default: str = "") -> str:
        return (self._env.get(name) or "").strip() or default

    def integer(self, name: str, default: int, low: int, high: int) -> int:
        raw = self.text(name)
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be a whole number") from None
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
        return value

    def number(self, name: str, default: float, low: float, high: float) -> float:
        raw = self.text(name)
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{name} must be a number") from None
        if not low <= value <= high:      # also refuses "nan"
            raise ValueError(f"{name} must be between {low:g} and {high:g}")
        return value

    def flag(self, name: str, default: bool) -> bool:
        raw = self.text(name).lower()
        if not raw:
            return default
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{name} must be 0 or 1")

    def choice(self, name: str, default: str, allowed: tuple[str, ...]) -> str:
        raw = self.text(name).lower()
        if not raw:
            return default
        if raw not in allowed:
            raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
        return raw

    def prefixes(self, name: str, default: tuple[str, ...]) -> tuple[str, ...]:
        raw = self.text(name)
        if not raw:
            return default
        parts = tuple(p.strip() for p in raw.split(",") if p.strip())
        if any(not (p.startswith("+") and p[1:].isdigit()) for p in parts):
            raise ValueError(f"{name} must be a list such as +33,+237")
        return parts

    def public_url(self, name: str) -> str:
        raw = self.text(name).rstrip("/")
        if not raw:
            return ""
        try:
            parts = urlsplit(raw)
            parts.port                     # a bad port is only seen when it is read
        except ValueError:
            raise ValueError(f"{name} is not a valid address") from None
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError(f"{name} must be a public https address")
        if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
            raise ValueError(f"{name} must hold the host only, without a path or a sign-in")
        return raw
