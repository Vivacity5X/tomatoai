# Tomato AI Platform

I built Tomato as an internal LLM gateway for product teams. Teams use one OpenAI-compatible API while the gateway owns provider selection, fallback, privacy filtering, usage traces, budgets, prompt versions, and evaluation runs. This repository is a runnable single-process reference implementation; its HTTP boundary and tables make the data plane, control plane, and background work easy to split as traffic grows.

## Run locally

Use Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). From the repository directory, create the environment and install the dependencies:

```powershell
uv venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and add your provider credentials. Then start the server:

```powershell
uv run uvicorn app:app --reload
```

If you prefer to activate the environment first, run `\.venv\Scripts\Activate.ps1` and then use `uvicorn app:app --reload`.

Or run `docker build -t tomato-ai .` and `docker run --env-file .env -p 8000:8000 -v tomato-data:/app/data tomato-ai`.

The server is at `http://localhost:8000`; the interactive API reference is `/docs`, the small admin dashboard is `/admin`, and `/health` reports which provider keys are configured. Set a strong `ADMIN_TOKEN` and keep `.env` private. I do not commit credentials.

## Gateway use

Set `ENABLE_TEST_HOOKS=true` to expose the evaluator hooks. They remain off by default. The provider names accepted by the chaos header are `groq` and `gemini`.

```powershell
$team = Invoke-RestMethod -Method Post http://localhost:8000/api/eval/team -ContentType 'application/json' -Body '{"name":"support","rpm":60,"budget_inr":1000,"blocked_topics":[]}'
Invoke-RestMethod -Method Post http://localhost:8000/v1/chat/completions -Headers @{Authorization="Bearer $($team.api_key)"} -ContentType 'application/json' -Body '{"model":"auto","messages":[{"role":"user","content":"Summarize a refund policy"}]}'
```

The gateway accepts OpenAI chat message, tool, and stream fields and replaces incoming model names with the configured provider model. `X-Tomato-Chaos: fail-provider=groq` excludes Groq for that request and tries the other configured provider. If a provider is not configured, it is not a usable route. `model: auto` uses the team policy (`cheapest`, `fastest`, or `quality`).

## Four implementation phases

### Phase 1 — Gateway and provider resilience

`POST /v1/chat/completions` supports OpenAI-compatible chat payloads, tools passthrough, and SSE streaming. Groq and Gemini share the same gateway contract. The route order follows each team's policy, and request failures fall through to the next provider. The required chaos hook exercises that route. Provider calls have a finite timeout; the gateway returns a clear 502 when every configured provider fails.

### Phase 2 — Team controls and safety

Teams receive independent bearer keys, a requests-per-minute allowance, token and INR spend ceilings, blocked-topic terms, and a configurable routing policy (`cheapest`, `fastest`, or `quality`). Phone, email, Aadhaar-like number, and PAN-like identifier patterns are redacted from user text before provider calls. Retryable provider errors (429, 5xx, and network/timeouts) receive up to three attempts with exponential backoff; repeated failures open an in-process circuit breaker and route to another provider. Per-team prompt versions can be added and promoted without changing the gateway deployment. Requests can ask for JSON Schema output; the gateway validates the returned JSON and makes one repair attempt.

### Phase 3 — Traces, cache, evals, and admin

The gateway writes request traces to SQLite and exposes team spend, request counts, errors, cache hit rate, and p50/p95 latency at `/api/admin/dashboard`. `/admin` renders a small dashboard. The response cache uses a team-scoped hash of normalized request content and tool/schema settings, plus a TTL; exact matching avoids semantic false positives. This first version is deliberately an exact cache, not an embedding-based semantic cache. `/api/admin/evals/run` runs a supplied dataset across prompt versions and configured providers and reports expected-substring accuracy, elapsed time, and estimated INR cost.

### Phase 4 — Refund reference agent and deployment

`POST /agent/refund` looks up a seeded mock order and asks the routed model for an explanation. Its model call goes through the same provider adapter and trace store. A Dockerfile provides a minimal container deployment. The admin endpoint and evaluator hooks are intended for a trusted internal network until proper identity, TLS termination, persistent production storage, and operational controls are added.

## Control plane API

All `/api/admin/*` endpoints require `Authorization: Bearer $ADMIN_TOKEN`.

| Endpoint | Purpose |
|---|---|
| `POST /api/admin/teams` | Create a team and return its one-time API key |
| `PATCH /api/admin/teams/{team_id}/policy` | Change routing policy using `{"policy":"fastest"}` |
| `GET /api/admin/dashboard` | Teams, traces, latency, errors, spend, and cache metrics |
| `GET /api/admin/prompts/{name}` | List prompt versions |
| `POST /api/admin/prompts/{name}/versions` | Add a version with `{"template":"... {question}"}` |
| `POST /api/admin/prompts/{name}/promote/{version}` | Promote a prompt without a deploy |
| `POST /api/admin/evals/run` | Compare versions with `{"prompt":"refund-agent","dataset":[{"input":"...","expected":"..."}],"models":["groq","gemini"]}` |
| `GET /api/admin/evals` | List saved eval runs |

The evaluator hooks are exactly `POST /api/eval/team` with optional `rpm`, `budget_inr`, and `blocked_topics`, returning `api_key`, and `GET /api/eval/providers` returning the accepted names. They are available only when `ENABLE_TEST_HOOKS=true`.

## Design notes and limits

The hot path ends after the provider response is validated, accounting is updated, and the trace is written. In this reference build, SQLite trace writes and RPM accounting are synchronous, and the circuit breaker is in process. A production deployment should enqueue redacted trace events to a durable queue, and use shared Redis state for breakers and distributed limits. The current cache is exact-match and team-isolated; semantic reuse needs a real embedding index, threshold calibration, and retrieval tests before it can be enabled safely. Provider-reported usage drives cost accounting when present; some providers may omit usage on streamed responses, so streaming usage is not yet fully accounted. The streaming path supports provider SSE and tools passthrough, but it does not retry after response bytes have begun. Load-test results, shadow traffic, and a truly tool-executing agent are follow-up production work.

## Configuration

See `.env.example` for provider model names, prices, latency/quality route hints, cache TTL/threshold, test hook flag, and database path. `GROQ_API_KEY` and `GEMINI_API_KEY` are secrets; rotate any key that has been pasted into a public or shared channel. The configured prices are dollars per million tokens, converted using `USD_INR`.
