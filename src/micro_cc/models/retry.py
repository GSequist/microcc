"""Request retries and first-event stream priming, shared by every api module.

A stream that connects but never sends a byte is retried like any failed request,
because prime_stream awaits its first event inside the retry loop. A transient failure
after that (dropped connection, 5xx, overloaded) re-sends the whole request and yields a
`stream_reset` event first, so the caller discards the partial turn before the replay.
"""

import asyncio
import os
import re
import sys
import time
from collections.abc import Callable
from contextvars import ContextVar

from micro_cc.models.types import ContextOverflowError

BASE_SLEEP = 2
MAX_RETRY_AFTER = 60  # longest server-asked wait we honor

# Who wants an event per model call in this context (headless does): answered (model_call) and failed attempts.
on_model_call: ContextVar[Callable[[dict], None] | None] = ContextVar("on_model_call", default=None)


def _report_failed(label: str, attempt: int, e: BaseException, http=None) -> None:
    listener = on_model_call.get()
    if listener is None:
        return
    headers = getattr(http, "headers", None) or {}
    listener({"type": "model_call_failed", "call": label, "attempt": attempt, "error": f"{type(e).__name__}: {e}",
              "request_id": getattr(e, "request_id", None) or headers.get("request-id") or headers.get("x-request-id")})


def first_event_timeout(default: float) -> float:
    """The provider's first-event budget unless MICROCC_FIRST_EVENT_TIMEOUT overrides it.
    A timeout re-sends the whole prompt, so too tight a budget turns slow calls into heavy retries."""
    raw = os.getenv("MICROCC_FIRST_EVENT_TIMEOUT")
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return default


async def prime_stream(gen, timeout: float, received=lambda: 0, ceiling: float = 480):
    """Await `gen`'s first item; return a generator that replays it then continues. Raises TimeoutError (closing `gen`
    first) after `timeout` with no new bytes (`received()`, so keep-alive comments count), or after `ceiling` in all.
    CancelledError passes through untouched."""
    task = asyncio.ensure_future(anext(gen))
    seen, end = 0, time.monotonic() + max(timeout, ceiling)
    try:
        while not (await asyncio.wait({task}, timeout=min(timeout, max(end - time.monotonic(), 0))))[0]:
            got = received()
            if got == seen or time.monotonic() >= end:
                break
            seen = got
    finally:
        timed_out = not task.done()
        if timed_out:
            task.cancel()
            await asyncio.wait({task})
    if timed_out:
        await gen.aclose()
        raise asyncio.TimeoutError
    first = task.result()

    async def _replay():
        yield first
        async for event in gen:
            yield event

    return _replay()


_TRANSIENT_NAMES = {"APIConnectionError", "APITimeoutError", "InternalServerError", "OverloadedError",
                    "RateLimitError", "ServiceUnavailableError", "APIError"}  # bare APIError = in-stream error event
_TRANSIENT_TYPES = {"overloaded_error", "api_error", "server_error", "rate_limit_error", "rate_limit_exceeded", "timeout"}


def is_transient(e: BaseException) -> bool:
    """Connection/timeout/5xx/429/overloaded; auth and other 4xx are not worth a re-send."""
    import httpx
    if isinstance(e, (asyncio.TimeoutError, ConnectionError, httpx.TransportError)):
        return True
    status = getattr(e, "status_code", None)
    if isinstance(status, int) and status != 200:  # in-stream errors arrive on a 200 response
        return status in (408, 429) or status >= 500
    body = getattr(e, "body", None)
    err = body.get("error", body) if isinstance(body, dict) else None
    if isinstance(err, dict):
        code = err.get("code")
        if isinstance(code, int):
            return code in (408, 429) or code >= 500
        if err.get("type") in _TRANSIENT_TYPES or code in _TRANSIENT_TYPES:
            return True
    return type(e).__name__ in _TRANSIENT_NAMES


class ThinkingRejected(Exception):
    """A 400 naming replayed thinking (invalid signature, edited prefix, undecryptable reasoning): resending
    the same body fails again, so model_call resends without the thinking instead."""


_THINKING_400 = re.compile(r"thinking|signature|encrypted|reasoning", re.I)


def is_thinking_rejection(e: BaseException) -> bool:
    return getattr(e, "status_code", None) == 400 and bool(_THINKING_400.search(str(e)))


_OVERFLOW = re.compile(r"prompt is too long|exceed context limit|context_length_exceeded|exceeds the context window"
                       r"|maximum context length|exceeds the maximum number of tokens", re.I)


def is_context_overflow(e: BaseException) -> bool:
    """A 400, or an in-stream error (no status, or the stream's own 200), saying the input doesn't fit the window."""
    return (getattr(e, "status_code", None) in (None, 200, 400)
            and bool(_OVERFLOW.search(f"{getattr(e, 'code', None) or ''} {e}")))


async def _open(send, *, stream, decode, decode_stream, timeout, retries, label):
    """Run `send()` up to `retries` times with exponential backoff; None after the last failure.
    Raised at once, since a resend can't help: ContextOverflowError, ThinkingRejected, and any 403 as it came
    (its message is for the user, e.g. a spending limit)."""
    for attempt in range(retries):
        http = None  # the SDK stream's HTTP response
        try:
            raw = await send()
            if stream:
                http = getattr(raw, "response", None)
                return await prime_stream(decode_stream(raw), timeout, lambda: getattr(http, "num_bytes_downloaded", 0))
            return decode(raw)
        except Exception as e:
            if is_context_overflow(e):
                raise ContextOverflowError(str(e)) from e
            if getattr(e, "status_code", None) == 403:
                _report_failed(label, attempt + 1, e, http)
                raise
            if is_thinking_rejection(e):
                raise ThinkingRejected(str(e)) from e
            print(f"\n[{label}]: {e}", file=sys.stderr, flush=True)  # stderr: stdout may be a JSON stream
            _report_failed(label, attempt + 1, e, http)
            if attempt < retries - 1:
                headers = getattr(getattr(e, "response", None), "headers", None) or {}
                try:
                    asked = float(headers.get("retry-after-ms") or 0) / 1000 or float(headers.get("retry-after") or 0)
                except ValueError:  # an HTTP date: keep our own backoff
                    asked = 0
                sleep_time = max(BASE_SLEEP * (2 ** attempt), min(asked, MAX_RETRY_AFTER))
                print(f"\n[{label}]: Retrying in {sleep_time}s (attempt {attempt + 1}/{retries})...", file=sys.stderr, flush=True)
                await asyncio.sleep(sleep_time)
            else:
                print(f"\n[{label}]: Failed after {retries} attempts", file=sys.stderr, flush=True)
    return None


async def _resilient(gen, reopen, retries, label):
    """Iterate `gen`; on a transient mid-stream failure yield stream_reset and continue on a fresh stream."""
    resets = 0
    while True:
        try:
            async for event in gen:
                yield event
            return
        except Exception as e:
            if resets >= retries or not is_transient(e):
                raise
            resets += 1
            _report_failed(label, resets, e)
            print(f"\n[{label}]: stream dropped mid-turn: {e}; re-sending ({resets}/{retries})", file=sys.stderr, flush=True)
            yield {"type": "stream_reset", "error": f"{type(e).__name__}: {e}", "attempt": resets}
            await asyncio.sleep(BASE_SLEEP * (2 ** (resets - 1)))
            gen = await reopen()
            if gen is None:
                raise e


async def retry_call(send, *, stream, decode, decode_stream, timeout, retries, label):
    """Open the call with retries; a stream is also re-sent (bounded) if it dies mid-turn. None if exhausted."""
    reopen = lambda: _open(send, stream=stream, decode=decode, decode_stream=decode_stream,
                           timeout=timeout, retries=retries, label=label)
    first = await reopen()
    if not stream or first is None:
        return first
    return _resilient(first, reopen, retries, label)
