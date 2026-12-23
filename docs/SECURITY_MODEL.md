# 🛡️ Security Model

What the gateway does to protect itself and the data passing through it. It has **not** had an independent security review.

---

## 1. Authentication Layer

- **API Key Hashing**: Keys are stored using **Argon2id** — the winner of the Password Hashing Competition. Even if the database is breached, raw keys cannot be recovered.
- **Constant-Time Verification**: All key comparisons use `secrets.compare_digest()` to prevent side-channel timing attacks.
- **Multi-Tenant Isolation**: Every request is scoped to a `tenant_id`. Budgets, rate limits, logs and cached responses are kept per tenant.

## 2. Public vs. Protected Paths

The `AuthenticationMiddleware` allows unauthenticated access only to a defined whitelist:

```
/         /health       /docs
/redoc    /openapi.json /metrics
```

All other paths (including `/v1/chat/completions`) require a valid `Authorization: Bearer` header. The middleware also injects `X-Request-ID` and `X-Correlation-ID` on every response for traceability.

## 3. Dynamic Guardrails

### Prompt Injection Mitigation

Handled by `PromptSafetyScrubber` before the request reaches the routing engine.

- **Text Normalization**: Input is normalized (whitespace, case) before scanning to defeat obfuscation attempts.
- **Pattern Matching**: Detects "Ignore previous instructions", "DAN" mode attempts, and system prompt leakage probes.
- **Action**: Blocked with `403 Forbidden`, error code `policy_violation`, including the `matched_pattern` field in the response.

### PII Redaction

Controlled by `settings.logging.log_pii_redaction`. When enabled:

- Emails, SSNs, credit card numbers, and phone numbers in message text are replaced using regular expressions.
- This happens **before the provider call**, so the model sees the redacted text. Images and tool call arguments are not scanned.

## 4. Financial Budget Enforcement

The worst-case cost is reserved atomically in Redis before the provider call, then corrected. Limits apply per API key per day and per tenant per month. A request that would pass one gets `402 Payment Required`, and if Redis is unreachable it is refused.

## 5. Resilience & Defense-in-Depth

- **Distributed Circuit Breaker**: Global circuit states stored in Redis. If a provider exceeds failure thresholds, the circuit opens to prevent cascading failures.
- **Rate Limiting**: Redis-backed Token Bucket algorithm prevents DoS attacks and enforces fair usage per API key.
- **Non-Root Container**: The `Dockerfile` runs the application as a non-root user (`appuser`).

## 6. Logging & Audit

- **Immutable Request Logs**: Every request is logged to `request_logs` in PostgreSQL with a unique `request_id` (UUID).
- **Sanitization**: All logged payloads are PII-scrubbed before storage.
- **Structured JSON**: All logs are emitted as structured JSON for integration with SIEM tools.

## 📡 Security Response Headers

The gateway injects the following headers on every response:

- `X-Request-ID` — unique request identifier.
- `X-Correlation-ID` — OpenTelemetry trace ID.
- `Strict-Transport-Security` (HSTS)
- `Content-Security-Policy` (CSP)
- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
