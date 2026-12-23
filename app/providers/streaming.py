"""
Convert provider stream events into OpenAI-style SSE chunks.

Every provider adapter yields these, so clients see one format. The token usage
reported by the provider travels in a final chunk with an empty "choices" list,
which the gateway reads for cost tracking.
"""

import json
import time
import uuid
from typing import AsyncIterator, Optional

import httpx


class ChunkBuilder:
    """Builds the chunks of a single response."""

    def __init__(self, model: str):
        self.id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self.model = model

    def _sse(self, choices: list, **extra) -> str:
        chunk = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": choices,
            **extra,
        }
        return f"data: {json.dumps(chunk)}\n\n"

    def role(self) -> str:
        return self._sse([{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}])

    def text(self, text: str) -> str:
        return self._sse([{"index": 0, "delta": {"content": text}, "finish_reason": None}])

    def tool_call(self, index: int, call_id: Optional[str] = None, name: Optional[str] = None,
                  arguments: str = "") -> str:
        """The start of a tool call (with id and name), or more of its arguments."""
        call = {"index": index, "function": {"arguments": arguments}}
        if call_id:
            call.update(id=call_id, type="function")
            call["function"]["name"] = name
        return self._sse([{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": None}])

    def finish(self, reason: str) -> str:
        return self._sse([{"index": 0, "delta": {}, "finish_reason": reason}])

    def usage(self, prompt_tokens: Optional[int], completion_tokens: Optional[int]) -> str:
        usage = {}
        if prompt_tokens is not None:
            usage["prompt_tokens"] = prompt_tokens
        if completion_tokens is not None:
            usage["completion_tokens"] = completion_tokens
        return self._sse([], usage=usage)


async def iter_sse_data(response: httpx.Response) -> AsyncIterator[dict]:
    """Yield the JSON payload of each 'data:' line."""
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        yield json.loads(payload)
