# 📖 API Reference

Comprehensive, ground-truth specification for the Universal LLM Gateway API — verified directly against the live source code.

---

## 🟢 Public Endpoints

### Health Check

`GET /health` — No authentication required. Returns `{"status": "ok"}`.

### Prometheus Metrics

`GET /metrics` — No authentication required. Returns OpenMetrics-compatible Prometheus data.

### Interactive Docs

`GET /docs` — Swagger UI (when running locally). Also available at `/redoc`.

---

## 🔐 Chat Completions

### `POST /v1/chat/completions`

OpenAI-compatible chat completion endpoint.

**Authentication**: `Authorization: Bearer <GATEWAY_API_KEY>` header required on all `POST /v1/*` routes.

**Request Body** (Selected Fields):

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `model` | string | ✅ | Model ID (e.g. `gpt-4o`, `gemini-1.5-pro`). Use `auto` for gateway default. |
| `messages` | array | ✅ | List of `{role, content}` objects. |
| `stream` | boolean | ❌ | If `true`, returns an SSE stream. Default: `false`. |
| `temperature` | float | ❌ | Sampling temperature (0–2). |
| `max_tokens` | integer | ❌ | Maximum tokens to generate. |
| `ensemble_strategy` | string | ❌ | `"fastest"` — enables Model Racing mode. |
| `ensemble_models` | array | ❌ | List of model IDs to race (used with `ensemble_strategy`). |

**Custom Request Headers**:

| Header | Description |
| :--- | :--- |
| `X-Cache-Bypass: true` | Forces a cache miss and refreshes the entry. |

**Response Headers** (on all `2xx` responses):

| Header | Description |
| :--- | :--- |
| `X-Request-ID` | Unique UUID for this request (correlation). |
| `X-Correlation-ID` | Trace ID aligned with OpenTelemetry spans. |
| `X-Provider` | Provider that served the request (e.g. `openai`, `anthropic`, `google`). |
| `X-Cache-Status` | `HIT` \| `MISS` \| `BYPASS`. |
| `X-Response-Time-Ms` | Gateway end-to-end latency in milliseconds. |
| `X-Tenant-Budget-Remaining` | Remaining daily USD budget for the tenant (omitted if no budget configured). |

> [!NOTE]
> `X-Request-ID` and `X-Correlation-ID` are also injected by the `AuthenticationMiddleware` on **every** response, including errors.

**Streaming Response**: When `stream: true`, the gateway returns `Content-Type: text/event-stream` (SSE). Each chunk is a `data: {...}\n\n` line. The last chunk is `data: [DONE]\n\n`.

---

## 🛑 Error Codes

| Status | Code | Meaning |
| :--- | :--- | :--- |
| `401` | `invalid_api_key` | API key is missing, invalid, or has been revoked. |
| `402` | `budget_exceeded` | Tenant has exceeded their configured daily USD spend limit. |
| `403` | `policy_violation` | Prompt was flagged for injection attempt or unsafe content. |
| `422` | `validation_error` | Request body failed Pydantic schema validation. |
| `429` | `rate_limit_exceeded` | Too many requests for this API key (token-bucket enforced). |
| `502` | `provider_error` | The downstream LLM provider returned an error. |
| `503` | `circuit_breaker_open` | Provider circuit breaker is open due to repeated failures. |
| `500` | `internal_server_error` | Unhandled exception (includes `correlation_id` in response body). |

> [!IMPORTANT]
> All error responses include a `correlation_id` field in the body for log tracing.

---

## 🛠️ Admin Endpoints

*These endpoints are currently managed via the `scripts/cli.py` admin tool, not REST API. Direct REST admin routes are planned for a future release.*

- **CLI Health**: `python scripts/cli.py health`
- **Stats**: `python scripts/cli.py stats`
- **List Keys**: `python scripts/cli.py keys list`
- **Create Key**: `python scripts/cli.py keys create <tenant> <name> --limit 60 --budget 10.0`
