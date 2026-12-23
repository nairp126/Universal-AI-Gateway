"""
Anthropic provider adapter.
Supports Requirement 3.2 (Claude Sonnet 4.5, Claude Haiku 4.5).
"""

import json
import time
import uuid
from typing import AsyncIterator, List

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger
from app.providers.base import (
    ProviderAdapter,
    ProviderError,
    ProviderTimeoutError,
    ProviderRateLimitError,
    ProviderAuthError,
)
from app.providers.circuit_breaker import CircuitBreaker
from app.providers.retry import retry_with_backoff
from app.providers.streaming import ChunkBuilder, iter_sse_data
from app.providers.content import (
    arguments_of, choice_name, parse_data_url, text_of, turns, wire_id,
)
from app.schemas.chat import (
    FunctionCall,
    ToolCall,
    ChatRequest,
    ChatResponse,
    Choice,
    Message,
    Usage,
)

logger = get_logger(__name__)

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_API_VERSION = "2023-06-01"

# Anthropic stop_reason -> OpenAI finish_reason
FINISH_REASONS = {
    "end_turn": "stop",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "refusal": "content_filter",
    "tool_use": "tool_calls",
}


def _blocks(message) -> list:
    """One gateway message as Anthropic content blocks."""
    if message.role == "tool":
        return [{"type": "tool_result", "tool_use_id": wire_id(message.tool_call_id), "content": message.content}]
    if isinstance(message.content, str):
        blocks = [{"type": "text", "text": message.content}] if message.content else []
    else:
        blocks = []
        for part in message.content or []:
            if part.type == "text":
                blocks.append({"type": "text", "text": part.text})
            else:
                media_type, data = parse_data_url(part.image_url.url)
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
    for call in message.tool_calls or []:
        blocks.append({"type": "tool_use", "id": wire_id(call.id), "name": call.function.name,
                       "input": arguments_of(call)})
    return blocks


def _tool_choice(choice):
    if isinstance(choice, dict):
        return {"type": "tool", "name": choice_name(choice)}
    return {"type": {"required": "any"}.get(choice, choice)}


class AnthropicProvider(ProviderAdapter):
    """
    Adapter for Anthropic's Messages API.
    Transforms between OpenAI-compatible gateway format and Anthropic's format.
    """

    def __init__(self):
        settings = get_settings()
        self._api_key = settings.providers.anthropic_api_key or ""
        self._timeout = settings.providers.timeout
        self._circuit = CircuitBreaker(name="anthropic")
        self._client = httpx.AsyncClient(
            base_url=ANTHROPIC_BASE_URL,
            timeout=httpx.Timeout(self._timeout),
            headers={
                "x-api-key": self._api_key,
                "anthropic-version": ANTHROPIC_API_VERSION,
                "Content-Type": "application/json",
            },
        )

    def is_configured(self) -> bool:
        return bool(self._api_key)

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def supported_models(self) -> List[str]:
        return [
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-haiku-5-5",
        ]

    def transform_request(self, request: ChatRequest) -> dict:
        """
        Transform OpenAI-format request to Anthropic Messages API format.

        Key differences:
        - Anthropic uses 'system' as a top-level parameter, not a message
        - Messages must alternate user/assistant (no system role in messages)
        - 'max_tokens' is required in Anthropic (default to 16000)
        """
        system_messages = [text_of(m.content) for m in request.messages if m.role == "system"]
        user_messages = []
        for role, group in turns(request.messages):
            if len(group) == 1 and group[0].role != "tool" and isinstance(group[0].content, str) \
                    and not group[0].tool_calls:
                content = group[0].content
            else:
                content = [block for message in group for block in _blocks(message)]
            user_messages.append({"role": role, "content": content})

        payload = {
            "model": request.model,
            "messages": user_messages,
            # Thinking tokens count against this limit, so leave room for them
            "max_tokens": request.max_tokens or 16000,
        }

        if system_messages:
            payload["system"] = "\n\n".join(system_messages)

        # temperature and top_p are not sent: current Claude models reject them
        if request.stop:
            payload["stop_sequences"] = request.stop
        if request.stream:
            payload["stream"] = True
        if request.tools:
            payload["tools"] = [
                {
                    "name": tool.function.name,
                    "description": tool.function.description or "",
                    "input_schema": tool.function.parameters or {"type": "object", "properties": {}},
                }
                for tool in request.tools
            ]
            if request.tool_choice:
                payload["tool_choice"] = _tool_choice(request.tool_choice)

        return payload

    def transform_response(self, response: dict, model: str) -> ChatResponse:
        """Transform Anthropic Messages response to OpenAI-compatible format."""
        # Extract text from content blocks
        content_blocks = response.get("content", [])
        text = ""
        for block in content_blocks:
            if block.get("type") == "text":
                text += block.get("text", "")

        tool_calls = [
            ToolCall(id=b["id"], function=FunctionCall(name=b["name"], arguments=json.dumps(b.get("input", {}))))
            for b in content_blocks
            if b.get("type") == "tool_use"
        ]

        # Map Anthropic stop_reason to OpenAI finish_reason
        stop_reason = response.get("stop_reason", "end_turn")
        finish_reason = FINISH_REASONS.get(stop_reason, "stop")

        # Token usage
        usage_data = response.get("usage", {})

        return ChatResponse(
            id=response.get("id", f"msg-{uuid.uuid4().hex[:12]}"),
            object="chat.completion",
            created=int(time.time()),
            model=response.get("model", model),
            choices=[
                Choice(
                    index=0,
                    message=Message(
                        role="assistant",
                        content=text or (None if tool_calls else ""),
                        tool_calls=tool_calls or None,
                    ),
                    finish_reason=finish_reason,
                )
            ],
            usage=Usage(
                prompt_tokens=usage_data.get("input_tokens", 0),
                completion_tokens=usage_data.get("output_tokens", 0),
                total_tokens=(
                    usage_data.get("input_tokens", 0)
                    + usage_data.get("output_tokens", 0)
                ),
            ),
        )

    async def chat_completion(self, request: ChatRequest) -> ChatResponse:
        """Execute chat completion via Anthropic Messages API."""
        if not await self._circuit.is_available():
            raise ProviderError(
                message="Anthropic circuit breaker is open",
                provider=self.provider_name,
                status_code=503,
            )

        if get_settings().mock_llm:
            return ChatResponse(
                id=f"mock-msg-{uuid.uuid4().hex[:12]}",
                object="chat.completion",
                created=int(time.time()),
                model=request.model,
                choices=[
                    Choice(
                        index=0,
                        message=Message(role="assistant", content=f"Mock response from {self.provider_name} (Claude) for model {request.model}"),
                        finish_reason="stop"
                    )
                ],
                usage=Usage(prompt_tokens=15, completion_tokens=25, total_tokens=40)
            )

        async def _do_request():
            payload = self.transform_request(request)
            try:
                resp = await self._client.post("/messages", json=payload)
                self._handle_error_response(resp)
                await self._circuit.record_success()
                return self.transform_response(resp.json(), request.model)
            except httpx.TimeoutException:
                await self._circuit.record_failure()
                raise ProviderTimeoutError(self.provider_name, self._timeout)
            except ProviderError as exc:
                if exc.status_code not in (400, 413, 422):
                    await self._circuit.record_failure()
                raise
            except Exception as e:
                await self._circuit.record_failure()
                raise ProviderError(
                    message=f"Anthropic request failed: {e}",
                    provider=self.provider_name,
                    original_error=e,
                )

        return await retry_with_backoff(
            _do_request,
            max_retries=3,
            non_retryable_exceptions=(ProviderAuthError,),
        )

    async def stream_completion(self, request: ChatRequest) -> AsyncIterator[str]:
        """Stream via the Messages API, converted to OpenAI-style chunks."""
        if not await self._circuit.is_available():
            raise ProviderError(
                message="Anthropic circuit breaker is open",
                provider=self.provider_name,
                status_code=503,
            )

        payload = self.transform_request(request.model_copy(update={"stream": True}))
        chunks = ChunkBuilder(request.model)
        prompt_tokens = None
        completion_tokens = None
        stop_reason = None
        calls = 0

        try:
            async with self._client.stream("POST", "/messages", json=payload) as resp:
                if resp.status_code != 200:
                    await resp.aread()  # the error body is needed below
                self._handle_error_response(resp)
                await self._circuit.record_success()
                async for event in iter_sse_data(resp):
                    kind = event.get("type")
                    if kind == "message_start":
                        usage = event["message"].get("usage", {})
                        prompt_tokens = sum(
                            usage.get(key) or 0
                            for key in (
                                "input_tokens",
                                "cache_creation_input_tokens",
                                "cache_read_input_tokens",
                            )
                        )
                        yield chunks.role()
                    elif kind == "content_block_start" and event["content_block"].get("type") == "tool_use":
                        block = event["content_block"]
                        yield chunks.tool_call(calls, block["id"], block["name"])
                        calls += 1
                    elif kind == "content_block_delta":
                        if event["delta"].get("type") == "text_delta":
                            yield chunks.text(event["delta"]["text"])
                        elif event["delta"].get("type") == "input_json_delta":
                            yield chunks.tool_call(calls - 1, arguments=event["delta"]["partial_json"])
                    elif kind == "message_delta":
                        # output_tokens here is the running total, not an increment
                        completion_tokens = event.get("usage", {}).get("output_tokens")
                        stop_reason = event.get("delta", {}).get("stop_reason")
                    elif kind == "error":
                        raise ProviderError(
                            message=f"Anthropic stream error: {event['error'].get('message')}",
                            provider=self.provider_name,
                        )
            if stop_reason:
                yield chunks.finish(FINISH_REASONS.get(stop_reason, "stop"))
            yield chunks.usage(prompt_tokens, completion_tokens)
        except httpx.TimeoutException:
            await self._circuit.record_failure()
            raise ProviderTimeoutError(self.provider_name, self._timeout)
        except ProviderError as exc:
            if exc.status_code not in (400, 413, 422):
                await self._circuit.record_failure()
            raise

    async def health_check(self) -> bool:
        """Check Anthropic API reachability."""
        try:
            # Anthropic doesn't have a models endpoint; use a minimal request
            resp = await self._client.post(
                "/messages",
                json={
                    "model": "claude-haiku-5-5",
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                },
            )
            return resp.status_code in (200, 400)  # 400 = API works, just bad request
        except Exception:
            return False

    def _handle_error_response(self, resp: httpx.Response) -> None:
        """Map Anthropic HTTP errors to gateway ProviderErrors."""
        if resp.status_code == 200:
            return
        if resp.status_code == 401:
            raise ProviderAuthError(self.provider_name)
        if resp.status_code == 429:
            retry_after = resp.headers.get("retry-after")
            raise ProviderRateLimitError(
                self.provider_name,
                retry_after=int(retry_after) if retry_after else None,
            )
        raise ProviderError(
            message=f"Anthropic returned {resp.status_code}: {resp.text[:200]}",
            provider=self.provider_name,
            status_code=resp.status_code,
        )
