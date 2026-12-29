"""Provider-independent response contract: dict-shaped history, attribute-shaped content blocks."""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Literal, TypedDict


@dataclass
class ContentBlock:
    type: str
    text: str = ""
    thinking: str = ""
    # Anthropic: thinking signature, checked on replay. Responses API: encrypted_content (opaque blob).
    signature: str = ""
    # Anthropic redacted_thinking payload (opaque); replayed as-is like a signature.
    data: str = ""
    name: str = ""
    input: dict = field(default_factory=dict)
    # tool_use call id; Responses API reasoning item id, needed to replay it ahead of its function_call.
    id: str = ""
    # JSONDecodeError message when streamed tool args don't parse; input stays {}, id/name kept for an is_error result.
    parse_error: str = ""
    # Wire-specific state, namespaced by vendor, replayed only on that wire: {"google": {"thought_signature": "..."}}.
    provider_data: dict = field(default_factory=dict)


class Usage(TypedDict, total=False):
    # Total input incl. cached tokens; output for this call.
    input: int
    output: int
    # Cache split for miss detection; absent when the provider doesn't report caching.
    cache_read: int
    cache_write: int


@dataclass
class Response:
    content: list = field(default_factory=list)
    usage: Usage = field(default_factory=dict)
    # Anthropic naming ("max_tokens", "refusal", ...); other adapters map onto it, "" if unknown.
    stop_reason: str = ""
    stop_details: object = None
    # Anthropic message id (the next call's diagnostics.previous_message_id) and the server's cache-miss verdict.
    id: str = ""
    cache_miss_reason: str = ""
    response_id: str = ""  # any provider's; `id` stays Anthropic's, which is sent back to it


class ContextOverflowError(Exception):
    """The request is larger than the model's context window: resending the same body fails again."""


class ModelStreamError(Exception):
    """The provider reported a failure inside the stream; `body` is what retry.is_transient reads."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(f"{code}: {message}" if code else message)
        self.body = {"code": code}


class TextDelta(TypedDict):
    type: Literal["text_delta"]
    text: str


class ThinkingDelta(TypedDict):
    type: Literal["thinking_delta"]
    thinking: str


class ToolUseStart(TypedDict):
    type: Literal["tool_use_start"]
    id: str
    name: str


class ToolUseDelta(TypedDict):
    """A piece of a call's argument JSON, for live display; the parsed call comes in block_end and the response."""
    type: Literal["tool_use_delta"]
    id: str
    delta: str


class BlockEnd(TypedDict):
    """A finished block, the same object the final response holds. Chat wires only know at the end of the stream."""
    type: Literal["block_end"]
    block: ContentBlock


class CitationDelta(TypedDict):
    type: Literal["citation_delta"]
    citation: object  # raw Anthropic SDK citation


class ResponseEvent(TypedDict):
    type: Literal["response"]
    response: Response
    usage: Usage


class StreamReset(TypedDict):
    """Stream died mid-turn and was re-sent: drop everything streamed before this."""
    type: Literal["stream_reset"]
    error: str
    attempt: int


StreamEvent = TextDelta | ThinkingDelta | ToolUseStart | ToolUseDelta | BlockEnd | CitationDelta | ResponseEvent | StreamReset
ResponseStream = AsyncIterator[StreamEvent]
