"""The ID a caller receives is the one the request log stores."""

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.api.dependencies import authenticate_api_key, enforce_rate_limits
from app.api.routes import request_logger
from app.db.database import get_db
from app.main import app


def test_logged_request_id_matches_the_response_header():
    app.dependency_overrides[authenticate_api_key] = lambda: None
    app.dependency_overrides[enforce_rate_limits] = lambda: None
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    try:
        with patch.object(request_logger, "log_request_async", new=AsyncMock()) as log:
            response = TestClient(app).post(
                "/v1/chat/completions",
                headers={"Cache-Control": "no-cache"},
                json={"model": "gpt-6-luna", "messages": [{"role": "user", "content": "id check"}]},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert log.await_args.kwargs["request_id"] == response.headers["X-Request-ID"]
