"""The agent: history of the conversation and requests to Claude (design, section 11).

`AnthropicLLM` is the only code that touches the SDK. `History` holds an append-only record: once
a reply is in, nothing before it changes, because the API ties the model's thinking to the exact
messages that came before. `InterviewAgent` makes one request at a time and commits nothing: the
session decides whether a reply is still wanted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from typing import Any

from ..questionnaire import Questionnaire
from .config import VoiceSettings
from .prompts import app_note, system_blocks
from .types import (
    AgentEvent,
    LLMClient,
    LLMError,
    Reply,
    ReplyFailed,
    SpeechDelta,
    StillWorking,
    ToolCall,
    ToolStarted,
    Usage,
)

logger = logging.getLogger("ndara.voice.agent")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
CONNECT_TIMEOUT_S = 3.0
KEEP_CONNECTION_S = 300.0
"""How long an unused connection to the API stays open. The default of the HTTP library is 5 s,
less than a question and its answer: nearly every turn would then open a new one."""
CACHE_FRESH_S = 240.0
"""The prompt cache lives five minutes. Used less than four minutes ago, it needs no pre-warm."""

_NOT_REPLAYED = {"tool_use", "thinking", "redacted_thinking", "connector_text"}
"""Blocks written by a model that then declined. The API wants them left out of the history."""


# --------------------------------------------------------------------------
# Content blocks
# --------------------------------------------------------------------------

def _field(block: Any, name: str) -> Any:
    """Blocks are plain dictionaries here, but a test double may use objects."""
    return block.get(name) if isinstance(block, Mapping) else getattr(block, name, None)


def _after_fallback(content: Sequence[Any]) -> int:
    """Index of the first block written by the model that finished the reply."""
    return max((n + 1 for n, b in enumerate(content) if _field(b, "type") == "fallback"),
               default=0)


def _to_replay(content: Sequence[Any]) -> list[Any]:
    """The reply as it must be sent back: exactly as it came, except after a fallback in the
    middle of a reply. The calls and the thinking of the model that declined are then left out."""
    start = _after_fallback(content)
    return [block for n, block in enumerate(content)
            if n >= start or _field(block, "type") not in _NOT_REPLAYED]


# --------------------------------------------------------------------------
# The SDK
# --------------------------------------------------------------------------

class AnthropicLLM:
    """The only user of the SDK. Turns SDK events into the events of types.py and SDK errors into
    LLMError. Imports anthropic when it is created."""

    def __init__(self, settings: VoiceSettings) -> None:
        import anthropic
        import httpx2

        self._sdk = anthropic
        # Retries are decided by the agent, which knows whether something was already spoken.
        self._client = anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key or None, max_retries=0,
            timeout=anthropic.Timeout(settings.llm_timeout_s, connect=CONNECT_TIMEOUT_S),
            http_client=anthropic.DefaultAsyncHttpxClient(limits=httpx2.Limits(
                max_connections=100, max_keepalive_connections=20,
                keepalive_expiry=KEEP_CONNECTION_S)))
        self._cache_used: float | None = None

    @property
    def signed_in(self) -> bool:
        """Whether the SDK found a key or another sign-in. No request is made."""
        client = self._client
        return bool(client.api_key or client.auth_token or client.credentials)

    async def close(self) -> None:
        await self._client.close()

    @asynccontextmanager
    async def stream(self, request: dict[str, Any]) -> AsyncIterator[AsyncIterator[Any]]:
        """Leaving the context closes the HTTP stream, which cancels the request."""
        try:
            async with (self._client.beta.messages.stream(**request) as response,
                        aclosing(self._events(response)) as events):
                yield events
        except self._sdk.AnthropicError as error:
            raise self._translated(error) from error

    async def _events(self, response: Any
                      ) -> AsyncIterator[SpeechDelta | ToolStarted | StillWorking | Reply]:
        tool_json: dict[int, str] = {}
        try:
            async for event in response:
                if event.type == "text" and not event.replayed:
                    yield SpeechDelta(event.text)
                    continue
                if event.type == "content_block_start":
                    if event.content_block.type == "fallback":
                        tool_json.clear()              # the model that declined was cut anywhere
                    elif event.content_block.type == "tool_use":
                        tool_json[event.index] = ""
                        yield ToolStarted(event.content_block.name)
                        continue
                elif event.type == "content_block_delta":
                    if event.delta.type == "input_json_delta" and event.index in tool_json:
                        tool_json[event.index] += event.delta.partial_json
                # Nothing to act on, but a sign of life: while the model thinks, the API sends an
                # empty event about once a second.
                yield StillWorking()
            message = await response.get_final_message()
            if message.stop_reason == "tool_use":
                # The SDK reads a cut-off input as if it were complete. This does not.
                for text in tool_json.values():
                    json.loads(text or "{}")
        except self._sdk.AnthropicError as error:
            raise self._translated(error) from error
        except ValueError as error:
            # The text of the error holds the caller's words: it is not logged, nor chained.
            raise LLMError("incomplete", type(error).__name__) from None
        self._cache_used = time.monotonic()
        yield _as_reply(message)

    async def prewarm(self, request: dict[str, Any]) -> Usage | None:
        """Write the prompt cache ahead of a call. None when it is still fresh."""
        now, before = time.monotonic(), self._cache_used
        if before is not None and now - before < CACHE_FRESH_S:
            return None
        self._cache_used = now                         # two calls arriving together: one request
        try:
            message = await self._client.beta.messages.create(**request)
        except self._sdk.AnthropicError as error:
            self._cache_used = before
            raise self._translated(error) from error
        return _usage(message.usage)

    def _translated(self, error: Exception) -> LLMError:
        """An SDK error as an LLMError. Its detail names the error and holds no content."""
        sdk = self._sdk
        status = getattr(error, "status_code", None)
        detail = f"{type(error).__name__} {status}" if status else type(error).__name__
        if isinstance(error, sdk.APITimeoutError):
            return LLMError("timeout", detail)
        if isinstance(error, sdk.APIConnectionError):
            return LLMError("connection", detail)
        # In the middle of a stream, the status is the one of the stream: 200. The type tells.
        kind = getattr(error, "type", None)
        if status in (429, 503, 529) or kind in ("overloaded_error", "rate_limit_error"):
            return LLMError("overloaded", detail)
        return LLMError("api_error", detail)


def _usage(usage: Any) -> Usage:
    """Tokens of the whole request. After a fallback, the attempts that were declined count too."""
    parts = [usage]
    iterations = list(getattr(usage, "iterations", None) or ())
    if any(_field(i, "type") == "fallback_message" for i in iterations):
        parts = iterations
    total = Usage()
    for part in parts:
        total += Usage(input_tokens=_field(part, "input_tokens") or 0,
                       output_tokens=_field(part, "output_tokens") or 0,
                       cache_read_tokens=_field(part, "cache_read_input_tokens") or 0,
                       cache_write_tokens=_field(part, "cache_creation_input_tokens") or 0)
    return total


def _as_reply(message: Any) -> Reply:
    """A finished SDK message. Its blocks become plain dictionaries, with the names and the values
    of the API, so that they go back unchanged."""
    content = tuple(block.to_dict() for block in message.content)
    calls = [b for b in content[_after_fallback(content):] if b["type"] == "tool_use"]
    first = calls[0] if calls else None
    return Reply(
        content=content,
        text="".join(b.get("text", "") for b in content if b["type"] == "text"),
        tool_call=ToolCall(first["id"], first["name"], first.get("input") or {}) if first else None,
        extra_tool_ids=tuple(b["id"] for b in calls[1:]),
        stop_reason=message.stop_reason or "",
        usage=_usage(message.usage),
        model=message.model,
        fallback=any(_field(i, "type") == "fallback_message"
                     for i in (message.usage.iterations or ())))


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------

class History:
    """What the model has been told.

    `committed` only grows. It is empty or ends with a reply of the model. The turn in preparation
    lives outside it: results of the last calls, words of the caller, facts from the app. Until a
    reply is committed, that turn can still change.
    """

    def __init__(self) -> None:
        self._committed: list[dict[str, Any]] = []
        self._results: list[dict[str, Any]] = []
        self._words: list[str] = []
        self._facts: tuple[str, ...] = ()
        self._result_waits = False

    @property
    def committed(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._committed)

    def add_words(self, text: str) -> None:
        """Something the caller said, in their exact words."""
        if text.strip():
            self._words.append(text)

    def add_result(self, tool_id: str, text: str, *, is_error: bool = False,
                   needs_model: bool = False) -> None:
        result: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
        if is_error:
            result["is_error"] = True
        self._results.append(result)
        self._result_waits = self._result_waits or needs_model

    def set_facts(self, facts: Sequence[str]) -> None:
        """Replace the facts of the open turn."""
        self._facts = tuple(facts)

    def drop_words(self) -> None:
        """After a refusal: the same words would be refused again. Tool results stay, because the
        API wants one for each call."""
        self._words.clear()

    def can_ask(self) -> bool:
        """Whether there is something to answer: words, or a result that needs a reply."""
        return bool(self._words) or self._result_waits

    def _open_turn(self) -> list[dict[str, Any]]:
        blocks = [*self._results, *({"type": "text", "text": text} for text in self._words)]
        if not blocks:
            return []
        turn: list[dict[str, Any]] = [{"role": "user", "content": blocks}]
        if self._facts:
            turn.append({"role": "system", "content": app_note(self._facts)})
        return turn

    def messages(self) -> list[dict[str, Any]]:
        """The committed part, the open turn, then the facts."""
        return [*self._committed, *self._open_turn()]

    def commit(self, reply: Reply) -> None:
        """Add the open turn and the reply, in one go."""
        if not self._open_turn():
            raise ValueError("no turn is open: the reply answers nothing")
        self._close_turn({"role": "assistant", "content": _to_replay(reply.content)})

    def commit_heard(self, text: str) -> None:
        """The caller heard this beginning of a reply that never ended. It becomes a reply of its
        own. A note from the app could not quote it, because the model may have repeated words of
        the caller in it."""
        if text.strip() and self._open_turn():
            self._close_turn({"role": "assistant",
                              "content": [{"type": "text", "text": text.strip()}]})

    def _close_turn(self, reply: dict[str, Any]) -> None:
        self._committed += [*self._open_turn(), reply]
        self._results, self._words, self._facts = [], [], ()
        self._result_waits = False


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------

class InterviewAgent:
    """One conversation with the model."""

    history: History

    def __init__(self, llm: LLMClient, questionnaire: Questionnaire, settings: VoiceSettings, *,
                 tools: Sequence[dict[str, Any]]) -> None:
        self.history = History()
        self._llm = llm
        self._silence = settings.llm_timeout_s
        self._total = settings.llm_total_s
        # The same on every request, pre-warm included: a change here loses the cache. The
        # `thinking` parameter is left out because it cannot be turned off on this model.
        self._base: dict[str, Any] = {
            "model": settings.model,
            "max_tokens": settings.max_tokens,
            "system": system_blocks(questionnaire),
            "tools": list(tools),
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            "output_config": {"effort": settings.effort},
            "betas": [FALLBACK_BETA],
        }

    def request(self) -> dict[str, Any]:
        """The next request: the top-level cache_control also caches the conversation so far."""
        return {**self._base, "fallbacks": "default", "cache_control": {"type": "ephemeral"},
                "messages": self.history.messages()}

    async def prewarm(self) -> Usage | None:
        """Read the system prompt and the tools into the cache, without producing anything. A
        failure costs a little time on the first turn, nothing else."""
        request = {**self._base, "max_tokens": 0,
                   "messages": [{"role": "user", "content": "Hello."}]}
        try:
            return await self._llm.prewarm(request)
        except LLMError as error:
            logger.warning("cache pre-warm failed: %s", error)
            return None

    def reply(self) -> AsyncIterator[AgentEvent]:
        """One request, with a single retry when nothing was spoken yet.

        Ends with one Reply or one ReplyFailed. Commits nothing. Closing the iterator cancels the
        request. What is asked is fixed by this call, not by the first step of the iterator.

        Two limits: `llm_timeout_s` without any sign of life from the API, which every event
        resets, and `llm_total_s` for the whole reply, retry included, which nothing resets.
        """
        if not self.history.can_ask():
            raise ValueError("nothing to ask the model")
        return self._answers(self.request())

    async def _answers(self, request: dict[str, Any]) -> AsyncIterator[AgentEvent]:
        end = asyncio.get_running_loop().time() + self._total
        for attempt in (1, 2):
            spoken = False
            try:
                async with AsyncExitStack() as stack:
                    stream = await self._soon(
                        stack.enter_async_context(self._llm.stream(request)), end)
                    events = aiter(stream)
                    while True:
                        try:
                            event = await self._soon(anext(events), end)
                        except StopAsyncIteration:
                            raise LLMError("incomplete", "no final message") from None
                        if isinstance(event, StillWorking):
                            continue
                        if isinstance(event, Reply):
                            yield self._judged(event)
                            return
                        if isinstance(event, SpeechDelta) and event.text.strip():
                            spoken = True
                        yield event
            except LLMError as error:
                again = attempt == 1 and not spoken and error.reason in ("connection", "incomplete")
                logger.warning("model request failed%s: %s", ", trying again" if again else "",
                               error)
                if not again:
                    yield ReplyFailed(error.reason)
                    return

    async def _soon(self, step: Any, end: float) -> Any:
        """Wait for the next event, but neither too long nor past the end of the reply."""
        left = end - asyncio.get_running_loop().time()
        try:
            return await asyncio.wait_for(step, min(self._silence, left))
        except TimeoutError:
            raise LLMError("timeout", f"no event for {self._silence:g} s" if self._silence < left
                           else f"no complete reply in {self._total:g} s") from None

    @staticmethod
    def _judged(reply: Reply) -> Reply | ReplyFailed:
        """A reply is usable when it ended normally, with text, or with a call to run. Anything
        else, such as a reply cut at the token limit, is a failure."""
        if reply.stop_reason == "refusal":
            return ReplyFailed("refusal", reply.usage)
        if reply.stop_reason == "tool_use" and reply.tool_call is not None:
            return reply
        if reply.stop_reason == "end_turn" and reply.tool_call is None and reply.text.strip():
            return reply
        logger.warning("unusable reply, stop reason %s", reply.stop_reason or "missing")
        return ReplyFailed("incomplete", reply.usage)
