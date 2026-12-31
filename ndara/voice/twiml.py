"""The TwiML answers of the voice line (design, section 6).

Built with ElementTree, which escapes every value.
"""
from __future__ import annotations

from collections.abc import Mapping
from xml.etree import ElementTree as ET

from ..questionnaire import Questionnaire
from .config import LANGUAGE_CODES, Locale, VoiceSettings
from .script import phrase
from .types import Lang

MAX_HINTS = 50
_LABELS_PER_OPTION = 2


def _document(root: ET.Element) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(root, encoding="unicode")


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _voices(locale: Locale) -> dict[str, str]:
    return {"ttsProvider": locale.tts_provider, "voice": locale.voice,
            "transcriptionProvider": locale.stt_provider, "speechModel": locale.speech_model}


def option_hints(questionnaire: Questionnaire, lang: Lang) -> str:
    """Words that speech recognition should expect: the main labels of the choices. The list is
    kept short, because the speech provider limits its size."""
    hints: list[str] = []
    for step in questionnaire.steps:
        if step.type != "single_choice":
            continue
        for option in step.options:
            for label in (option.labels.get(lang) or [])[:_LABELS_PER_OPTION]:
                word = " ".join(label.replace(",", " ").split())
                if word and word not in hints:
                    hints.append(word)
    return ",".join(hints[:MAX_HINTS])


def relay_twiml(settings: VoiceSettings, *, language: Lang, token: str, hints: str) -> str:
    """Connect the call to our WebSocket server."""
    root = ET.Element("Response")
    connect = ET.SubElement(root, "Connect", action=settings.webhook_url("/voice/ended"),
                            method="POST")
    start = settings.locales[language]
    attributes: Mapping[str, str] = {
        "url": settings.socket_url(),
        "language": start.code,
        **_voices(start),
        # Twilio decides when the caller has finished, and waits when they pause to think.
        "turnDetection": "true",
        "turnMinSilence": str(settings.turn_min_silence_ms),
        "speechTimeout": str(settings.speech_timeout_ms),
        # Partial words only tell that the caller is talking. They are never used as an answer.
        "partialPrompts": "true",
        "includeInPrompt": "turn-state",
        "partialPromptOnHangup": "false",
        "interruptible": "any",
        "reportInputDuringAgentSpeech": "any",
        "dtmfDetection": "true",
        "echoPromptFiltering": _flag(settings.echo_filter),
        "applicationReconnect": "true",
        "events": "speaker-events tokens-played",
    }
    relay = ET.SubElement(connect, "ConversationRelay", dict(attributes))
    if hints:
        relay.set("hints", hints)
    for locale in settings.locales.values():
        ET.SubElement(relay, "Language", {"code": locale.code, **_voices(locale)})
    ET.SubElement(relay, "Parameter", name="token", value=token)
    return _document(root)


def _say_and_hang_up(key: str, language: Lang) -> str:
    root = ET.Element("Response")
    ET.SubElement(root, "Say", language=LANGUAGE_CODES[language]).text = phrase(key, language)
    ET.SubElement(root, "Hangup")
    return _document(root)


def refuse_twiml(reason: str, language: Lang, *, spoken: bool) -> str:
    """A call that is not taken. The caller hears why, or gets a busy tone, which costs nothing.
    The gate decides which (`Admission.spoken`)."""
    if not spoken:
        root = ET.Element("Response")
        ET.SubElement(root, "Reject", reason="busy")
        return _document(root)
    return _say_and_hang_up("line_busy" if reason == "busy" else "line_closed", language)


def ended_twiml(session_status: str, language: Lang) -> str:
    """After the conversation: hang up, with an apology when the connection has failed."""
    if session_status == "failed":
        return _say_and_hang_up("connection_lost", language)
    root = ET.Element("Response")
    ET.SubElement(root, "Hangup")
    return _document(root)
