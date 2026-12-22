# Tomato AI Platform

I built Tomato as an internal LLM gateway for product teams. Teams use one OpenAI-compatible API while the gateway owns provider selection, fallback, privacy filtering, usage traces, budgets, prompt versions, and evaluation runs. Local development can run as one process. Docker Compose runs the gateway, Redis, a trace worker, and an eval worker as separate services.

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

For separate gateway, queue, trace-worker, and eval-worker services, start the Compose stack:

```powershell
docker compose up --build
```

Stop it with `docker compose down`; named volumes keep Redis AOF data and the SQLite file. To discard local platform data, use `docker compose down -v`.

The server is at `http://localhost:8000`; the interactive API reference is `/docs`, the admin control plane is `/admin`, and `/health` reports which provider keys are configured. The control plane can create teams, adjust RPM/token/INR budgets and route policy, issue one-time keys, revoke keys, create/promote prompts, run evals, and inspect traces. Set a strong `ADMIN_TOKEN` and keep `.env` private. I do not commit credentials.

## Gateway use

Set `ENABLE_TEST_HOOKS=true` to expose the evaluator hooks. They remain off by default. The provider names accepted by the chaos header are `groq` and `gemini`.

```powershell
$team = Invoke-RestMethod -Method Post http://localhost:8000/api/eval/team -ContentType 'application/json' -Body '{"name":"support","rpm":60,"budget_inr":1000,"blocked_topics":[]}'
Invoke-RestMethod -Method Post http://localhost:8000/v1/chat/completions -Headers @{Authorization="Bearer $($team.api_key)"} -ContentType 'application/json' -Body '{"model":"auto","messages":[{"role":"user","content":"Summarize a refund policy"}]}'
```

The gateway accepts OpenAI chat message, tool, and stream fields and replaces incoming model names with the configured provider model. `X-Tomato-Chaos: fail-provider=groq` excludes Groq for that request and tries the other configured provider. If a provider is not configured, it is not a usable route. `model: auto` uses the team policy (`cheapest`, `fastest`, or `quality`).

## Implementation phases

### Phase 1 — Gateway and provider resilience

`POST /v1/chat/completions` supports OpenAI-compatible chat payloads, tools passthrough, and SSE streaming. Groq and Gemini share the same gateway contract. The route order follows each team's policy, and request failures fall through to the next provider. The required chaos hook exercises that route. Provider calls have a finite timeout; the gateway returns a clear 502 when every configured provider fails.

### Phase 2 — Team controls and safety

Teams receive independent bearer keys, a requests-per-minute allowance, token and INR spend ceilings, blocked-topic terms, and a configurable routing policy (`cheapest`, `fastest`, or `quality`). Phone, email, Aadhaar-like number, and PAN-like identifier patterns are redacted from user text before provider calls. Retryable provider errors (429, 5xx, and network/timeouts) receive up to three attempts with exponential backoff; repeated failures open an in-process circuit breaker and route to another provider. Per-team prompt versions can be added and promoted without changing the gateway deployment. Requests can ask for JSON Schema output; the gateway validates the returned JSON and makes one repair attempt.

### Phase 3 — Traces, semantic cache, evals, and admin

The gateway submits traces to a bounded in-process async queue, whose worker writes them to SQLite off the request path. The admin dashboard waits for queued writes before reading, then exposes team spend, request counts, errors, cache hit rate, dropped trace count, and p50/p95 latency at `/api/admin/dashboard`. `/admin` provides forms to create teams, change limits and policies, issue/revoke keys, manage prompt versions, and run evals. When Gemini credentials are configured, the cache embeds eligible single-turn user prompts with `EMBED_MODEL`, then compares cosine similarity against unexpired entries scoped to the team, routing policy, and generation settings. The configured `CACHE_THRESHOLD` and `CACHE_TTL` control reuse. Tools, schema-constrained requests, and multi-turn conversations use exact matching only. If embeddings are unavailable, the gateway safely falls back to exact matching. `/api/admin/evals/jobs` queues a dataset comparison in a background task; poll `/api/admin/evals/jobs/{id}` for prompt-version and provider results. `/api/admin/evals/run` remains available for a synchronous run.

### Phase 4 — Refund reference agent and deployment

`POST /agent/refund` runs a tool-calling refund agent over the seeded mock orders database. The model can call `get_order` and `request_refund`; refund mutations are restricted to the order in the request and require an explicit customer refund request. The agent loads the currently promoted `refund-agent` prompt and routes each model turn through the gateway's provider fallback, budget accounting, and trace pipeline. Tool results are returned in `tool_events` and model-call traces appear in the admin dashboard. A Dockerfile provides a minimal container deployment. The admin endpoint and evaluator hooks are intended for a trusted internal network until proper identity, TLS termination, persistent production storage, and operational controls are added.

## Control plane API

All `/api/admin/*` endpoints require `Authorization: Bearer $ADMIN_TOKEN`.

| Endpoint | Purpose |
|---|---|
| `POST /api/admin/teams` | Create a team and return its one-time API key |
| `PATCH /api/admin/teams/{team_id}` | Update name, RPM, INR budget, token budget, or blocked topics |
| `POST /api/admin/teams/{team_id}/keys` | Issue a one-time team key |
| `DELETE /api/admin/teams/{team_id}/keys` | Revoke a supplied team key |
| `PATCH /api/admin/teams/{team_id}/policy` | Change routing policy using `{"policy":"fastest"}` |
| `GET /api/admin/dashboard` | Teams, traces, latency, errors, spend, and cache metrics |
| `GET /api/admin/prompts/{name}` | List prompt versions |
| `POST /api/admin/prompts/{name}/versions` | Add a version with `{"template":"... {question}"}` |
| `POST /api/admin/prompts/{name}/promote/{version}` | Promote a prompt without a deploy |
| `POST /api/admin/evals/run` | Compare versions with `{"prompt":"refund-agent","dataset":[{"input":"...","expected":"..."}],"models":["groq","gemini"]}` |
| `POST /api/admin/evals/jobs` | Start a background eval and return a job status URL |
| `GET /api/admin/evals/jobs/{id}` | Poll a background eval job |
| `GET /api/admin/evals` | List saved eval runs |
| `GET /api/admin/shadow-report` | Sampled candidate comparison results |
| `POST /agent/refund` | Run the refund agent with `{"order_id":"ORD-1001","message":"Please issue a refund for this delivered order."}` |

## 50-stream load check

Run the reproducible local harness with:

```powershell
uv run python scripts/load_test.py --concurrency 50
```

It starts an in-process mock provider and a gateway, warms each path with 10 streams, then sends 50 concurrent SSE requests. The gateway reports `X-Tomato-Gateway-Pre-Provider-Ms`, measured from request handling through auth, validation, redaction, and routing up to the outbound provider call; this excludes provider processing. The harness also reports direct-provider and end-to-end timings, completed streams, and trace drops. It uses no real provider keys and writes a unique database under ignored `data/` per run.

Measured on the Windows development workspace (50 streams, 10 warmups per path, mock provider with a 25 ms delay): all 50 measured streams completed, 0 traces were dropped, and one sampled shadow comparison completed. The latest gateway pre-provider processing p95 was 295 ms, above the 50 ms goal. This local synthetic run therefore does not pass G2; repeat on the target deployment host after further profiling before making a performance claim.

The evaluator hooks are exactly `POST /api/eval/team` with optional `rpm`, `budget_inr`, and `blocked_topics`, returning `api_key`, and `GET /api/eval/providers` returning the accepted names. They are available only when `ENABLE_TEST_HOOKS=true`.

To try the agent with a team key, submit a lookup first: `{"order_id":"ORD-1001","message":"Check this order and explain the refund status."}`. Then try an explicit request: `{"order_id":"ORD-1001","message":"Please issue a refund for this delivered order."}`. The first call should use `get_order`; the second may call `request_refund` and changes only the local demo row. Inspect returned `tool_events` and `/api/admin/dashboard` traces.

### Phase 5 — Stream accounting and response hygiene

The SSE proxy parses provider event frames, removes reasoning-only deltas before forwarding, preserves content and tool-call deltas, reads final provider usage when available, updates team spend/token totals, and queues a trace when the stream ends. If a client disconnects or the stream errors, the partial usage (when supplied) is still recorded with an error marker. Since usage often arrives only at stream completion, a streamed request can cross a budget ceiling before the gateway knows the final provider token count; later requests are blocked using the updated totals.

## Design notes and limits

The hot path ends after the provider response is validated, accounting is updated, and the trace is queued. In Compose mode, traces and eval jobs go through persistent Redis Streams and separate workers; local mode uses in-process queues. Team settings, keys, usage, reports, and traces remain in SQLite on a shared local volume. RPM windows and circuit breakers are in process, so multiple gateway replicas do not yet coordinate these controls. Redis queues persist with AOF, while SQLite remains a reference store rather than a production database for high write volume. Semantic cache entries live in SQLite and embeddings are fetched from Gemini; this is suitable for a local reference deployment rather than high-volume vector search. Provider-reported usage drives cost accounting when present; some providers may omit usage on streamed responses. The streaming path supports provider SSE and tools passthrough, but it does not retry after response bytes have begun.

Shadow traffic is opt-in for non-streaming requests. Set `SHADOW_PROVIDER` to the candidate provider name and `SHADOW_SAMPLE_RATE` to a value from `0` to `1`. Sampled candidate calls run in the background, never replace the user response, and write similarity, latency, estimated cost, provider names, and errors to `/api/admin/shadow-report`. Candidate spend is included in team accounting. The comparison uses normalized text/tool-call string similarity, not a task-specific quality judge.

## Configuration

See `.env.example` for provider model names, prices, latency/quality route hints, cache TTL/threshold, test hook flag, database path, optional Redis URL, and shadow candidate/sample rate. `GROQ_CHAT_URL` and `GEMINI_CHAT_URL` can point to OpenAI-compatible endpoints for local tests. `GROQ_API_KEY` and `GEMINI_API_KEY` are secrets; rotate any key that has been pasted into a public or shared channel. The configured prices are dollars per million tokens, converted using `USD_INR`.
