"""
Adds rate limit headers to responses.

The limits themselves are enforced by `enforce_rate_limits` in
app.api.dependencies, which runs after authentication.
"""

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Reports the calling key's limit (Requirement 7.3)."""

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        result = getattr(request.state, "rate_limit", None)
        if result is not None:
            response.headers["X-RateLimit-Limit"] = str(result.limit)
            response.headers["X-RateLimit-Remaining"] = str(result.remaining)
            response.headers["X-RateLimit-Reset"] = str(int(result.reset_at))
        return response
