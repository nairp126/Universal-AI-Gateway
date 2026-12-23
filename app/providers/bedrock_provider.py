"""
AWS Bedrock provider adapter.
Supports Requirement 3.3 (Claude via Bedrock).
"""

import asyncio
import json
import time
import uuid
from urllib.parse import quote
from typing import AsyncIterator, List

import httpx
import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.eventstream import EventStreamBuffer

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
from app.providers.streaming import ChunkBuilder
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    Choice,
    Message,
    Usage,
)

logger = get_logger(__name__)

# Bedrock model ID mapping (gateway name → Bedrock model ARN/ID)
BEDROCK_MODEL_MAP = {
    "bedrock/claude-sonnet-5-6": "global.anthropic.claude-sonnet-5-6",
    "bedrock/claude-haiku-5-5": "global.anthropic.claude-haiku-5-5",
}


# Bedrock stopReason -> OpenAI finish_reason
FINISH_REASONS = {
    "end_turn": "stop",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "content_filtered": "content_filter",
}


class BedrockProvider(ProviderAdapter):
    """
    Adapter for AWS Bedrock's Converse API.

    Transforms gateway requests into Bedrock-compatible format.
    Handles Anthropic Claude models via Bedrock.

    Requests go through httpx, like the other adapters, and are signed with
    botocore's Signature Version 4 implementation.
    """

    def __init__(self):
        settings = get_settings()
        self._aws_region = settings.providers.aws_region
        self._aws_access_key = settings.providers.aws_access_key_id
        self._aws_secret_key = settings.providers.aws_secret_access_key
        self._aws_session_token = settings.providers.aws_session_token
        self._chain_credentials = None
        self._timeout = settings.providers.timeout
        self._circuit = CircuitBreaker(name="bedrock")
        self._base_url = (
            f"https://bedrock-runtime.{self._aws_region}.amazonaws.com"
        )
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout),
            headers={"Content-Type": "application/json"},
        )

    @property
    def provider_name(self) -> str:
        return "bedrock"

    @property
    def supported_models(self) -> List[str]:
        return list(BEDROCK_MODEL_MAP.keys())

    def _resolve_model_id(self, model: str) -> str:
        """Convert gateway model name to Bedrock model ID."""
        bedrock_id = BEDROCK_MODEL_MAP.get(model)
        if not bedrock_id:
            raise ProviderError(
                message=f"Unknown Bedrock model: {model}",
                provider=self.provider_name,
                status_code=400,
            )
        return bedrock_id

    def _model_url(self, model_id: str, action: str) -> str:
        return f"{self._base_url}/model/{quote(model_id, safe='')}/{action}"

    async def _credentials(self):
        """
        Keys from the settings if given, otherwise AWS's usual credential chain:
        environment, shared config, SSO, or the role of the container or instance.
        """
        if self._aws_access_key and self._aws_secret_key:
            return Credentials(self._aws_access_key, self._aws_secret_key, self._aws_session_token)

        def resolve():
            if self._chain_credentials is None:
                self._chain_credentials = botocore.session.get_session().get_credentials()
            # Freezing refreshes temporary credentials that are about to expire
            found = self._chain_credentials
            return found.get_frozen_credentials() if found else None

        try:
            credentials = await asyncio.to_thread(resolve)  # may call AWS
        except Exception as exc:
            logger.error("Could not load AWS credentials: %s", exc)
            credentials = None
        if credentials is None:
            raise ProviderAuthError(self.provider_name)
        return credentials

    async def _sign(self, url: str, payload: dict) -> tuple:
        """Return the request body and its AWS Signature Version 4 headers."""
        credentials = await self._credentials()
        body = json.dumps(payload).encode()
        request = AWSRequest(method="POST", url=url, data=body, headers={"Content-Type": "application/json"})
        SigV4Auth(credentials, "bedrock", self._aws_region).add_auth(request)
        return body, dict(request.headers)

    def transform_request(self, request: ChatRequest) -> dict:
        """
        Transform gateway request to Bedrock Converse API format.

        Bedrock Converse API uses a different message structure:
        - system: list of system content blocks
        - messages: list of {role, content} with content as list of blocks
        """
        system_blocks = []
        messages = []

        for msg in request.messages:
            if msg.role == "system":
                system_blocks.append({"text": msg.content})
            else:
                messages.append(
                    {
                        "role": msg.role,
                        "content": [{"text": msg.content}],
                    }
                )

        payload = {
            "messages": messages,
            "inferenceConfig": {},
        }

        if system_blocks:
            payload["system"] = system_blocks

        config = payload["inferenceConfig"]
        # temperature and topP are not sent: current Claude models reject them
        if request.max_tokens is not None:
            config["maxTokens"] = request.max_tokens
        if request.stop:
            config["stopSequences"] = request.stop

        return payload

    def transform_response(self, response: dict, model: str) -> ChatResponse:
        """Transform Bedrock Converse API response to gateway format."""
        # Extract text from output content blocks
        output = response.get("output", {})
        message = output.get("message", {})
        content_blocks = message.get("content", [])
        text = ""
        for block in content_blocks:
            if "text" in block:
                text += block["text"]

        # Map Bedrock stop reason
        stop_reason = response.get("stopReason", "end_turn")
        finish_reason = FINISH_REASONS.get(stop_reason, "stop")

        # Token usage
        usage_data = response.get("usage", {})

        return ChatResponse(
            id=f"bedrock-{uuid.uuid4().hex[:12]}",
            object="chat.completion",
            created=int(time.time()),
            model=model,
            choices=[
                Choice(
                    index=0,
                    message=Message(role="assistant", content=text),
                    finish_reason=finish_reason,
                )
            ],
            usage=Usage(
                prompt_tokens=usage_data.get("inputTokens", 0),
                completion_tokens=usage_data.get("outputTokens", 0),
                total_tokens=usage_data.get("totalTokens", 0),
            ),
        )

    async def chat_completion(self, request: ChatRequest) -> ChatResponse:
        """Execute chat completion via Bedrock Converse API."""
        if not await self._circuit.is_available():
            raise ProviderError(
                message="Bedrock circuit breaker is open",
                provider=self.provider_name,
                status_code=503,
            )

        if get_settings().mock_llm:
            return ChatResponse(
                id=f"mock-bedrock-{uuid.uuid4().hex[:12]}",
                object="chat.completion",
                created=int(time.time()),
                model=request.model,
                choices=[
                    Choice(
                        index=0,
                        message=Message(role="assistant", content=f"Mock response from {self.provider_name} (Llama/Claude) for model {request.model}"),
                        finish_reason="stop"
                    )
                ],
                usage=Usage(prompt_tokens=12, completion_tokens=22, total_tokens=34)
            )

        bedrock_model_id = self._resolve_model_id(request.model)

        async def _do_request():
            payload = self.transform_request(request)
            url = self._model_url(bedrock_model_id, "converse")

            try:
                body, headers = await self._sign(url, payload)
                resp = await self._client.post(url, content=body, headers=headers)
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
                    message=f"Bedrock request failed: {e}",
                    provider=self.provider_name,
                    original_error=e,
                )

        return await retry_with_backoff(
            _do_request,
            max_retries=3,
            non_retryable_exceptions=(ProviderAuthError,),
        )

    async def stream_completion(self, request: ChatRequest) -> AsyncIterator[str]:
        """Stream via ConverseStream, converted to OpenAI-style chunks."""
        if not await self._circuit.is_available():
            raise ProviderError(
                message="Bedrock circuit breaker is open",
                provider=self.provider_name,
                status_code=503,
            )

        url = self._model_url(self._resolve_model_id(request.model), "converse-stream")
        body, headers = await self._sign(url, self.transform_request(request))
        chunks = ChunkBuilder(request.model)
        usage = {}

        try:
            async with self._client.stream("POST", url, content=body, headers=headers) as resp:
                if resp.status_code != 200:
                    await resp.aread()  # the error body is needed below
                self._handle_error_response(resp)
                await self._circuit.record_success()
                # ConverseStream replies in AWS's binary event stream, not SSE
                buffer = EventStreamBuffer()
                async for data in resp.aiter_bytes():
                    buffer.add_data(data)
                    for message in buffer:
                        event = json.loads(message.payload or b"{}")
                        if message.headers.get(":message-type") != "event":
                            raise ProviderError(
                                message=f"Bedrock stream error: {event.get('message', message.headers.get(':exception-type'))}",
                                provider=self.provider_name,
                            )
                        kind = message.headers.get(":event-type")
                        if kind == "messageStart":
                            yield chunks.role()
                        elif kind == "contentBlockDelta" and "text" in event.get("delta", {}):
                            yield chunks.text(event["delta"]["text"])
                        elif kind == "messageStop":
                            yield chunks.finish(FINISH_REASONS.get(event.get("stopReason"), "stop"))
                        elif kind == "metadata":
                            usage = event.get("usage", {})
            yield chunks.usage(usage.get("inputTokens"), usage.get("outputTokens"))
        except httpx.TimeoutException:
            await self._circuit.record_failure()
            raise ProviderTimeoutError(self.provider_name, self._timeout)
        except ProviderError as exc:
            if exc.status_code not in (400, 413, 422):
                await self._circuit.record_failure()
            raise

    async def health_check(self) -> bool:
        """Check Bedrock API reachability."""
        try:
            url = self._model_url(list(BEDROCK_MODEL_MAP.values())[0], "converse")
            body, headers = await self._sign(url, {
                "messages": [{"role": "user", "content": [{"text": "ping"}]}],
                "inferenceConfig": {"maxTokens": 1},
            })
            resp = await self._client.post(url, content=body, headers=headers)
            # 200 or 403 (auth issue but API reachable) means the endpoint exists
            return resp.status_code in (200, 400, 403)
        except Exception:
            return False

    def _handle_error_response(self, resp: httpx.Response) -> None:
        """Map Bedrock HTTP errors to gateway ProviderErrors."""
        if resp.status_code == 200:
            return
        if resp.status_code in (401, 403):
            raise ProviderAuthError(self.provider_name)
        if resp.status_code == 429:
            retry_after = resp.headers.get("retry-after")
            raise ProviderRateLimitError(
                self.provider_name,
                retry_after=int(retry_after) if retry_after else None,
            )
        raise ProviderError(
            message=f"Bedrock returned {resp.status_code}: {resp.text[:200]}",
            provider=self.provider_name,
            status_code=resp.status_code,
        )
