"""Rejects oversized request bodies before they are read into memory."""

import json

from app.core.config import get_settings


class BodyLimitMiddleware:
    """Plain ASGI middleware, so chunked bodies are counted as they arrive."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        limit = get_settings().security.max_request_bytes
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > limit:
                return await self._reject(send, limit)

        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()  # later messages, such as a disconnect
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send, limit):
        content = json.dumps({"error": {
            "type": "validation_error",
            "message": f"The request is larger than the {limit} byte limit",
        }}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": content})
