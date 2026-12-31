"""Start the voice line: `python -m ndara.voice` (design, section 5).

The environment is read once, here. No value of it is ever printed, except the public address.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
from contextlib import suppress

from .agent import AnthropicLLM
from .config import VoiceSettings

try:
    import uvicorn

    from .app import INCOMING_PATH, VoiceLine, create_app
except ModuleNotFoundError as missing:
    sys.exit(f"The voice line needs the package {missing.name}: "
             "pip install -r requirements-voice.txt")

logger = logging.getLogger("ndara.voice")

QUIET = ("anthropic", "httpx2", "httpcore2")
"""They may log requests, and a request holds the words of a caller."""


class _Server(uvicorn.Server):
    """Asked to stop, uvicorn closes every socket at once. Here, the callers hear an apology
    first."""

    def __init__(self, config: uvicorn.Config, line: VoiceLine) -> None:
        super().__init__(config)
        self._line = line

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        goodbye = asyncio.ensure_future(self._line.close_calls())
        while not goodbye.done() and not self.force_exit:      # a second Ctrl+C does not wait
            await asyncio.wait({goodbye}, timeout=0.2)
        goodbye.cancel()
        await super().shutdown(sockets)


def _model(settings: VoiceSettings) -> AnthropicLLM | None:
    """The client of the model, or None when the SDK finds no key and no other sign-in."""
    llm = AnthropicLLM(settings)
    if llm.signed_in:
        return llm
    logger.warning("no sign-in for the model: calls run on rules and keypad")
    return None


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        settings = VoiceSettings.from_env(os.environ)
    except ValueError as error:
        logger.error("cannot start: %s", error)
        return 2
    problems = settings.problems()
    for problem in problems:
        logger.log(logging.ERROR if problem.blocking else logging.WARNING, "%s", problem.message)
    takes_calls = settings.enabled and not any(problem.blocking for problem in problems)

    try:
        llm = _model(settings) if takes_calls else None
    except ModuleNotFoundError as missing:
        logger.error("the package %s is missing: pip install -r requirements-voice.txt",
                     missing.name)
        return 2
    for name in QUIET:                                         # after the SDK has set its own level
        logging.getLogger(name).setLevel(logging.WARNING)

    app = create_app(settings, llm=llm)
    if takes_calls:
        logger.info("the line takes calls. Webhook of the number: %s (POST)",
                    settings.webhook_url(INCOMING_PATH))
    server = _Server(uvicorn.Config(
        app, host=settings.host, port=settings.port,
        workers=1,                                             # calls and limits are in memory
        lifespan="on", ws_max_size=65536, ws_ping_interval=20, ws_ping_timeout=20,
        timeout_graceful_shutdown=20, server_header=False,
        access_log=False, log_config=None), app.state.line)
    with suppress(KeyboardInterrupt):                          # comes back once all is closed
        server.run()
    return 0 if server.started else 1


if __name__ == "__main__":
    sys.exit(main())
