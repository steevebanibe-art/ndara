"""Who may talk to this server: signatures of Twilio, one-time tokens, and what is kept of a caller
(design, section 18).

Standard library only. The address that Twilio signs is built from NDARA_PUBLIC_URL. The `Host`
header is never used: whoever sends the request chooses it.
"""
from __future__ import annotations

import hmac
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import ip_address, ip_network

from ..models import hash_msisdn, new_id
from ..providers.telephony import signature_valide
from .config import SOCKET_PATH, VoiceSettings
from .types import Clock, Lang

logger = logging.getLogger("ndara.voice.security")

_REF_LETTERS = "23456789abcdefghjkmnpqrstuvwxyz"     # nothing that looks like something else


# --------------------------------------------------------------------------
# Twilio
# --------------------------------------------------------------------------

class TwilioGuard:
    """Tells whether a request really comes from Twilio, for our account. There is no unsigned
    mode: without an auth token, every answer is no."""

    def __init__(self, settings: VoiceSettings) -> None:
        self._settings = settings

    def webhook_ok(self, path: str, form: Mapping[str, str], signature: str | None) -> bool:
        """Twilio signs the full https address, then every field of the form."""
        return self._signed(self._settings.webhook_url(path), form, signature)

    def socket_ok(self, signature: str | None) -> bool:
        """The handshake has no form. Twilio signs the `wss` address written in the TwiML. Its
        documentation is not explicit about that, so the `https` form is accepted as well."""
        for scheme, url in (("wss", self._settings.socket_url()),
                            ("https", self._settings.webhook_url(SOCKET_PATH))):
            if self._signed(url, {}, signature):
                logger.info("socket signature valid for the %s address", scheme)
                return True
        return False

    def account_ok(self, account_sid: str) -> bool:
        return _same(self._settings.account_sid, account_sid)

    def _signed(self, url: str, form: Mapping[str, str], signature: str | None) -> bool:
        # A header may hold any byte, and comparing text beyond ASCII raises an error.
        if not signature or not signature.isascii():
            return False
        return signature_valide(self._settings.auth_token, url, dict(form), signature)


def _same(expected: str, given: str) -> bool:
    """Equal and not empty, in constant time. `given` comes from outside: any text is possible."""
    return bool(expected) and hmac.compare_digest(expected.encode("utf-8", "surrogatepass"),
                                                  given.encode("utf-8", "surrogatepass"))


# --------------------------------------------------------------------------
# The owner of the line, and the visitors of the page
# --------------------------------------------------------------------------

def is_owner(settings: VoiceSettings, token: str | None) -> bool:
    """Whether a request carries NDARA_ADMIN_TOKEN. When it is not set, nobody is the owner."""
    return _same(settings.admin_token, token or "")


def visitor_of(peer: str | None, forwarded_for: str) -> str:
    """The network address of a visitor, or "" when it cannot be told.

    This server is usually behind a proxy, which writes in `X-Forwarded-For` the address that it
    has seen. What stands on its left was sent by the visitor, and may be invented: the last public
    address counts. It is only used to share the places of the live feed, and is never kept.
    """
    for hop in (peer or "", *reversed(forwarded_for.split(","))):
        try:
            address = ip_address(hop.strip())
        except ValueError:
            continue
        if address.is_global:            # one home has a whole /64 of IPv6 addresses
            return (str(ip_network((address, 64), strict=False)) if address.version == 6
                    else str(address))
    return ""


# --------------------------------------------------------------------------
# One-time tokens
# --------------------------------------------------------------------------

class SessionTokens:
    """A token goes out in the TwiML and comes back in the first message of the socket. It ties
    the socket to a webhook that Twilio has signed. It works once, for one CallSid, for a
    minute."""

    def __init__(self, clock: Clock, *, ttl_s: float = 60.0) -> None:
        self._clock = clock
        self._ttl_s = ttl_s
        self._issued: dict[str, tuple[str, float]] = {}    # token -> CallSid, end of its life

    def issue(self, call_sid: str) -> str:
        now = self._clock()
        self._issued = {token: known for token, known in self._issued.items() if now < known[1]}
        token = secrets.token_urlsafe(32)
        self._issued[token] = (call_sid, now + self._ttl_s)
        return token

    def redeem(self, token: str, call_sid: str) -> bool:
        """True once. A token shown with the wrong CallSid is used up too."""
        owner, end = self._issued.pop(token, ("", 0.0))
        return self._clock() < end and _same(owner, call_sid)


# --------------------------------------------------------------------------
# The caller
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Caller:
    """What is kept of the person on the line. The number itself is not."""

    hash: str
    hidden: bool                         # they hide their number
    language: Lang                       # to start with


_KEYS = str.maketrans("abcdefghijklmnopqrstuvwxyz", "22233344455566677778889999")
_HIDDEN_WORDS = ("anonymous", "blocked", "private", "restricted", "unavailable", "unknown",
                 "withheld")
_HIDDEN_NUMBERS = {word.translate(_KEYS) for word in _HIDDEN_WORDS}
_SHORTEST_NUMBER = 8                     # digits, country code included


def is_hidden(number: str) -> bool:
    """Whether the caller hides their number. Twilio then gives a word, often spelled on the
    keypad: +266696687 is ANONYMOUS."""
    plain = number.strip().lstrip("+").lower()
    if plain.isdigit():
        return len(plain) < _SHORTEST_NUMBER or plain in _HIDDEN_NUMBERS
    return not plain or any(word in plain for word in _HIDDEN_WORDS)


def read_caller(form: Mapping[str, str], settings: VoiceSettings) -> Caller:
    """The caller of a signed webhook. The clear number is read and hashed here, and goes no
    further."""
    # A test call placed by the owner of the line: the person is at the other end.
    placed_by_us = form.get("Direction", "").startswith("outbound")
    number = form.get("To" if placed_by_us else "From", "")
    # Without a secret salt, a number is easily found again from its hash. The line is closed then
    # (`VoiceSettings.problems`), and no hash is made in any case.
    if is_hidden(number) or not settings.salt:
        return Caller(new_id("anon"), True, settings.default_language)
    return Caller(hash_msisdn(number, settings.salt), False, settings.language_for(number))


def new_call_ref() -> str:
    """The only name of a call outside this server. It is random: it says nothing of the caller."""
    return "c_" + "".join(secrets.choice(_REF_LETTERS) for _ in range(8))
