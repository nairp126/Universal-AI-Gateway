"""
Translation for OpenAI's Responses API.

gpt-6.2-sol and gpt-6.2-astra accept tools only there, so requests that involve
tools use it. Everything else goes to Chat Completions.
"""

import time
import uuid
from typing import AsyncIterator

from app.providers.base import ProviderError
from app.providers.content import choice_name, wire_id
from app.providers.streaming import ChunkBuilder, iter_sse_data
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    Choice,
    FunctionCall,
    Message,
    ToolCall,
    Usage,
)

RESPONSES_ONLY_FOR_TOOLS = ("gpt-6.2-sol", "gpt-6.2-astra")


def _content(message):
    if isinstance(message.content, str):
        return message.content
    parts = []
    for part in message.content:
        if part.type == "text":
            parts.append({"type": "input_text", "text": part.text})
        else:
            image = {"type": "input_image", "image_url": part.image_url.url}
            image["detail"] = part.image_url.detail or "auto"
            parts.append(image)
    return parts


def transform_request(request: ChatRequest) -> dict:
    items = []
    for message in request.messages:
        if message.role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": wire_id(message.tool_call_id),
                "output": message.content,
            })
            continue
        if message.content:
            items.append({"role": message.role, "content": _content(message)})
        for call in message.tool_calls or []:
            items.append({
                "type": "function_call",
                "call_id": wire_id(call.id),
                "name": call.function.name,
                "arguments": call.function.arguments,
            })

    payload = {"model": request.model, "input": items, "store": False}
    if request.max_tokens is not None:
        payload["max_output_tokens"] = max(16, request.max_tokens)
    if request.stream:
        payload["stream"] = True
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": tool.function.name,
                "description": tool.function.description or "",
                "parameters": tool.function.parameters or {"type": "object", "properties": {}},
                "strict": False,
            }
            for tool in request.tools
        ]
        if request.tool_choice:
            choice = request.tool_choice
            payload["tool_choice"] = (
                {"type": "function", "name": choice_name(choice)} if isinstance(choice, dict) else choice
            )
    return payload


def _finish_reason(response: dict, called: bool) -> str:
    if response.get("status") == "incomplete":
        reason = (response.get("incomplete_details") or {}).get("reason")
        return "content_filter" if reason == "content_filter" else "length"
    return "tool_calls" if called else "stop"


def _failure(error: dict) -> ProviderError:
    return ProviderError(
        message=f"OpenAI response failed: {(error or {}).get('message', 'unknown error')}",
        provider="openai",
    )


def transform_response(response: dict, model: str) -> ChatResponse:
    if response.get("status") == "failed":
        raise _failure(response.get("error"))
    text, calls = "", []
    for item in response.get("output", []):
        if item.get("type") == "message":
            text += "".join(c.get("text", "") for c in item.get("content", []) if c.get("type") == "output_text")
        elif item.get("type") == "function_call":
            calls.append(ToolCall(
                id=item["call_id"],
                function=FunctionCall(name=item["name"], arguments=item.get("arguments") or "{}"),
            ))
    usage = response.get("usage") or {}
    return ChatResponse(
        id=response.get("id", f"chatcmpl-{uuid.uuid4().hex[:12]}"),
        created=int(time.time()),
        model=response.get("model", model),
        choices=[Choice(
            message=Message(role="assistant", content=text or (None if calls else ""), tool_calls=calls or None),
            finish_reason=_finish_reason(response, bool(calls)),
        )],
        usage=Usage(
            prompt_tokens=usage.get("input_tokens", 0),
            completion_tokens=usage.get("output_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
        ),
    )


async def stream_chunks(http_response, model: str) -> AsyncIterator[str]:
    """Convert Responses API events into OpenAI chat completion chunks."""
    chunks = ChunkBuilder(model)
    calls = {}  # output_index -> tool call index
    started = False
    async for event in iter_sse_data(http_response):
        kind = event.get("type")
        if kind == "error":
            raise _failure(event)
        if kind == "response.failed":
            raise _failure(event["response"].get("error"))
        if not started:
            started = True
            yield chunks.role()
        if kind == "response.output_text.delta":
            yield chunks.text(event["delta"])
        elif kind == "response.output_item.added" and event["item"].get("type") == "function_call":
            index = calls[event["output_index"]] = len(calls)
            yield chunks.tool_call(index, event["item"]["call_id"], event["item"]["name"])
        elif kind == "response.function_call_arguments.delta":
            yield chunks.tool_call(calls[event["output_index"]], arguments=event["delta"])
        elif kind in ("response.completed", "response.incomplete"):
            response = event["response"]
            usage = response.get("usage") or {}
            yield chunks.finish(_finish_reason(response, bool(calls)))
            yield chunks.usage(usage.get("input_tokens"), usage.get("output_tokens"))
