# 🚀 Features

How the gateway's main features work. See the [README](../README.md) for what has and has not been tested.

---

## 🧠 Semantic Caching

Unlike exact-match caching, semantic caching identifies prompts that are conceptually similar, even if they aren't identical.

- **Vectorization**: Converts prompts into high-dimensional vectors using an embedding model.
- **Search**: Leverages **RediSearch** (KNN similarity, HNSW index). Skipped for requests with images or tools.
- **Threshold**: Configurable cosine similarity threshold (defaults to 0.95).
- **Bypass**: Clients can send `X-Cache-Bypass: true` to force a cache miss.
- **Status**: Response includes `X-Cache-Status: HIT | MISS | BYPASS`.
- **Scope**: Entries are never shared between tenants.

---

## 🏁 Model Ensembling (Racing)

Send one request to up to five models at once. You pay for all of them.

**Trigger**: Include in request body:
```json
{
  "ensemble_strategy": "fastest",
  "ensemble_models": ["gpt-6.2-sol", "gemini-3.8-flash"]
}
```

- **Fastest Wins**: The gateway dispatches the request to all listed models concurrently using `asyncio.as_completed`. The first successful response is returned. The others finish in the background, and every call is billed.
- **Fallback Safety**: If one provider is on an open circuit or fails, the other fulfills the request.

---

## 💰 Financial Guardrails & Budgeting

Enforced by `BudgetManager` (Redis-backed).

- **Reserve, then settle**: the worst-case cost is reserved atomically before a provider is called, then corrected to the real cost.
- **Two limits**: per API key per UTC day (`--cost-limit`), and per tenant per UTC month (default $100, set with `PUT /admin/tenants/{id}/budget`).
- **Alerts**: `BUDGET_WARNING` at 80%, and `BUDGET_EXCEEDED` with `402 Payment Required` when a request would pass a limit.
- **Redis down**: requests are refused with 503.
- **Visibility**: non-streaming responses include `X-Tenant-Budget-Remaining`.

---

## 🌐 Multi-Provider Routing

The `RoutingEngine` dispatches requests to the optimal provider based on the requested model name.

**Supported Providers** (all verified in `app/providers/`):

| Provider | Module | Example Models |
| :--- | :--- | :--- |
| OpenAI | `openai_provider.py` | `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6-luna` |
| Anthropic | `anthropic_provider.py` | `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-haiku-5-5` |
| Google Gemini | `google_provider.py` | `gemini-3.8-flash`, `gemini-3.5-flash-lite` |
| AWS Bedrock | `bedrock_provider.py` | `bedrock/claude-sonnet-5-6`, `bedrock/claude-haiku-5-5` |

---

## 🛡️ Content Safety & Guardrails

- **Regex Protection**: `PromptSafetyScrubber` runs before routing. Detects prompt injection, DAN attempts, and system prompt leakage probes. Request blocked with `403 policy_violation`.
- **Text Normalization**: Input is normalized before scanning to defeat whitespace/case obfuscation.
- **PII Redaction**: When `LOG_PII_REDACTION=true`, emails, SSNs, and credit cards in messages are masked **before logging** (provider sees unmasked content).
- **Circuit Breakers**: Per-provider state machines in Redis. On repeated failure, the circuit opens to prevent cascading timeouts.

---

## 📊 Observability

- **Prometheus Metrics**: `GET /metrics` — request counts, latency histograms, token and cost counters.
- **OpenTelemetry Tracing**: Span-level tracing for cache lookup, provider invocation, and token counting. Toggle via `ENABLE_TRACING=true/false`.
- **Structured JSON Logging**: All logs are structured JSON with `request_id`, `tenant_id`, `latency_ms`, and `status_code`.
- **Webhook Alerts**: `Notifier` service dispatches alerts to `WEBHOOK_URL` for budget events and circuit state changes.
