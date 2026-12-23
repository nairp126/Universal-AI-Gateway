# Universal LLM Gateway

One OpenAI-compatible API in front of OpenAI, Anthropic, Google Gemini and AWS Bedrock, with per-key and per-tenant spending limits. For a small team or student club that wants to share provider accounts without sharing the provider keys or overspending.

## Status

**Early. Not production ready.**

- It has **never been run against a real provider**. Providers are exercised against stubs, so expect problems on first live use.
- It has not had an independent security review.
- The Kubernetes manifests and Helm chart have been linted and rendered, not deployed to a cluster.
- Model names and prices are fixed in code. Check them against your providers' price lists, Bedrock's especially.

## What it does

- Chat completions with streaming, tool calling and inline images, translated for each provider
- API keys for your users, with a daily spending limit per key and a monthly limit per tenant
- Limits on requests per minute, and on which models a key may use
- Fallback to another provider when one is down, including for streams that have not started
- Exact-match and optional semantic caching, kept separate per tenant. Semantic caching is off by default: it sends prompts to OpenAI to be embedded, and those calls are not counted against budgets.
- Request log in PostgreSQL, Prometheus metrics, OpenTelemetry tracing

## Quick start

You need Docker with Compose. This starts in **mock mode**: replies are canned and no provider is called, so it costs nothing.

```bash
git clone https://github.com/nairp126/Universal-AI-Gateway.git
cd Universal-AI-Gateway
docker compose up -d --build
```

Create a tenant and a key. The first command prints the tenant ID that the second one needs.

```bash
docker compose exec gateway python -m app.cli tenants create -n demo
docker compose exec gateway python -m app.cli keys create -t <tenant-id> -n first-key --cost-limit 1
```

Call it with the key that was printed:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <api-key>" \
  -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

### Using real providers

Create a `.env` file next to `docker-compose.yml`, then run `docker compose up -d` again. Set keys only for the providers you use.

```bash
MOCK_LLM=false
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
GOOGLE_API_KEY=...
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
ADMIN_API_KEY=<a long random string>
```

`ADMIN_API_KEY` turns on the admin API under `/admin`; send it as `X-Admin-Token`.

## Models

| Provider | Models |
| :--- | :--- |
| OpenAI | `gpt-6.2-astra`, `gpt-6.2-sol` (default), `gpt-6-luna` |
| Anthropic | `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-haiku-5-5` |
| Google | `gemini-3.8-flash`, `gemini-3.5-flash-lite` |
| AWS Bedrock | `bedrock/claude-sonnet-5-6`, `bedrock/claude-haiku-5-5` |

`auto` means the default model (`DEFAULT_MODEL`), or another configured provider's model if there is no key for the default one. Any other name is an error.

## Spending limits

- The most a request could cost is reserved **before** any provider is called, then corrected to the real cost, so parallel requests cannot slip past a limit. A call that times out may still be billed, so it is counted on top of the fallback that replaced it, which can take spending slightly over.
- Without `max_tokens`, a request is capped at 16000 output tokens and reserves that much. Send a smaller value to fit under a small limit.
- Key limits reset each day (UTC), tenant limits each month. Tenants default to $100; change one with `PUT /admin/tenants/{id}/budget` and `{"monthly_cost_limit": 25}`.
- If Redis is unreachable, requests are refused, not run unchecked.
- Costs come from the token counts providers report and the prices in `app/services/cost_calculator.py`. Treat your provider's bill as the truth.

## Behaviour to know about

- **PII redaction changes the request.** With `LOG_PII_REDACTION=true` (the default), emails, phone numbers, card numbers and SSNs are replaced before the model sees them.
- The prompt-injection filter is a short list of phrases. It is easy to get around and can block harmless text.
- `temperature` and `top_p` only reach Gemini. The other current models reject them.
- Images must be base64 data URLs. The gateway does not download links.
- `claude-opus-5-6` and `claude-sonnet-5-6` cannot be forced to call a tool.
- A tool conversation started on another provider cannot fail over to Gemini.
- `/health`, `/metrics` and `/docs` need no key. Do not expose them publicly.

## Before putting it on a network

Put it behind TLS, change the database and Redis passwords, and do not publish ports 5432 or 6379. Run `alembic upgrade head` before starting a new version.

## Load

One machine (4 CPUs, Docker Desktop, 4 workers, instant stub upstream) served 12,000 requests, 50 at a time, without errors at 70 to 144 requests per second, alongside the database and Redis. The gateway's memory settled at about 690 MiB. That measures the gateway's overhead on a laptop, not real-world capacity. Request log rows are deleted after 90 days; set `REQUEST_LOG_RETENTION_DAYS` to change that, or `0` to keep them.

## Documentation

[Usage](docs/USAGE_GUIDE.md) · [API reference](docs/API_REFERENCE.md) · [Architecture](docs/ARCHITECTURAL_OVERVIEW.md) · [Security model](docs/SECURITY_MODEL.md) · [Development](docs/DEVELOPMENT_GUIDE.md) · [Deployment](docs/DEPLOYMENT_GUIDE.md) · [Contributing](CONTRIBUTING.md)

## License

[MIT + NO CLAUDE (MITNC-1.0)](LICENSE). It excludes Anthropic, PBC, so it is not an OSI-approved open source license.
