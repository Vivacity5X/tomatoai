# Tomato AI Platform

Tomato AI is a shared LLM gateway for product teams. It gives teams one OpenAI-compatible API for multiple model providers, routing, fallback, privacy filters, budgets, a semantic cache, prompt evaluation, traces, and a refund-agent example.

## The problem

Tomato’s teams call model providers directly. Provider outages interrupt customer support, spend is hard to predict, prompt versions are difficult to audit, and personal information can end up in logs. Each team also has to build its own provider integration and retry behavior.

Tomato AI puts those controls behind one API. A team sends a chat request to the gateway; the gateway authenticates the key, applies policy, routes to a provider, accounts for usage, and records a trace.

## Live deployment

- **API base:** [https://ckstomatoai.duckdns.org](https://ckstomatoai.duckdns.org)
- **Health:** [https://ckstomatoai.duckdns.org/health](https://ckstomatoai.duckdns.org/health)
- **Admin UI:** [https://ckstomatoai.duckdns.org/admin](https://ckstomatoai.duckdns.org/admin)
- **Source:** [github.com/Vivacity5X/tomatoai](https://github.com/Vivacity5X/tomatoai)

The demo runs on one Ubuntu EC2 instance with Docker Compose. Caddy terminates HTTPS. The gateway, Redis, trace worker, and eval worker run as separate containers on the same host. This is a live demo, not a highly available production deployment: SQLite and the containers share one machine and its attached storage.

The admin UI and admin APIs require the private `ADMIN_TOKEN`. It is not included here. API keys are returned only once by the team-creation endpoint; keep them private.

## Setup and configuration

The judge walkthrough below uses the deployed HTTPS service; it does not require a local server. The environment-variable template is [`.env.example`](.env.example). On the EC2 host, the private `.env` file supplies provider keys, the admin token, and the deployment hostname. Never commit that file.

Key settings in `.env.example`:

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY`, `GEMINI_API_KEY` | Provider credentials; blank in the example file. |
| `GROQ_MODEL`, `GEMINI_MODEL` | Chat models used by routing. |
| `EMBED_MODEL` | Gemini embedding model for eligible semantic-cache requests. |
| `ADMIN_TOKEN` | Private admin UI/API login; replace the placeholder with a random secret. |
| `ENABLE_TEST_HOOKS` | Enables the judge team-creation and provider-list endpoints. It is `false` by default. |
| `CACHE_THRESHOLD`, `CACHE_TTL` | Semantic-cache similarity threshold and lifetime in seconds. |
| `USD_INR`, provider `*_USD_IN`, `*_USD_OUT` | Rates used to estimate provider spend in INR. |
| `REDIS_URL` | Blank in the template; Docker Compose supplies the internal Redis URL. |
| `SHADOW_PROVIDER`, `SHADOW_SAMPLE_RATE` | Optional shadow candidate and sampling rate. Empty/zero disables it. |
| `DOMAIN` | Caddy hostname; set it to the DNS name used for public HTTPS. |

For an existing EC2 checkout, deploy a code update with `git pull origin main`, then `sudo docker compose up -d --build gateway trace-worker eval-worker`. Caddy and Redis do not need rebuilding for ordinary Python changes. Restart the gateway after changing gateway environment variables.

For first-time operator configuration on the EC2 host (the repository checkout is already present), use:

```bash
cd ~/tomatoai
cp .env.example .env
nano .env
sudo docker compose up --build -d
```

Set the provider keys, a newly generated admin token, `DOMAIN` to the DNS hostname, and `ENABLE_TEST_HOOKS=true` for judge hooks. Leave `REDIS_URL` blank because Compose injects its internal Redis address. Judges can skip these host setup steps and use the live URL above.

## Test logins and keys

There are no shared demo usernames or passwords. The admin UI asks for the private `ADMIN_TOKEN` configured on the server. Judges should receive it only through a private channel if admin access is part of the walkthrough; it must not be placed in this README or the public repository.

For API testing, `POST /api/eval/team` creates a disposable team and returns a one-time `api_key`. Use it as `Authorization: Bearer <api_key>`. The key is not recoverable from the server after the response, so keep it in the test shell and do not publish it.

## What it does

- Accepts OpenAI-shaped chat requests, SSE streaming, and tool-call payloads.
- Routes `model: "auto"` using a team policy: `cheapest`, `fastest`, or `quality`.
- Calls Groq and Gemini, retries provider failures, falls back between providers, and honors `X-Tomato-Chaos: fail-provider=<name>`.
- Authenticates teams with bearer keys and enforces per-key requests per minute plus team token and INR budgets.
- Redacts phone, email, Aadhaar-like, and PAN-like patterns before provider calls.
- Blocks configured topics and validates JSON-schema responses with one repair attempt.
- Uses Gemini embeddings for eligible semantic cache requests, with a threshold, TTL, and per-team isolation. Requests involving tools, schemas, or conversation history use exact matching.
- Stores versioned prompts, compares versions across models, and exposes traces and spend in the admin UI.
- Runs a refund-resolution agent using tools against a mock orders database.
- Includes an optional sampled shadow-call path for non-streaming requests. It is currently disabled in the live deployment.

## Architecture

```mermaid
flowchart LR
  Teams[Product teams and judge clients] -->|OpenAI-compatible HTTPS| Caddy[Caddy TLS proxy]
  Admin[Admin UI] --> Caddy
  Caddy --> Gateway[FastAPI gateway]
  Agent[Refund agent] --> Gateway
  Gateway -->|route, retry, fallback| Providers[Groq and Gemini]
  Gateway -->|trace and eval jobs| Redis[(Redis Streams with AOF)]
  Redis --> TraceWorker[Trace worker]
  Redis --> EvalWorker[Eval worker]
  Gateway --> Store[(SQLite control data)]
  TraceWorker --> Store
  EvalWorker --> Store
  Gateway --> Orders[(Mock orders table)]
```

The gateway handles requests. Redis Streams carry trace and eval jobs to background workers. SQLite stores teams, keys, usage, prompt versions, traces, eval runs, and mock orders. Docker Compose restarts the containers after an instance reboot.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the detailed request flow, table relationships, state ownership, and trade-offs.

## Judge walkthrough

The automated test hooks are enabled in the live deployment. The steps below use Windows PowerShell.

### 1. Check health and provider names

```powershell
$base = "https://ckstomatoai.duckdns.org"

Invoke-RestMethod "$base/health"
Invoke-RestMethod "$base/api/eval/providers"
```

The first endpoint reports configured providers. The second lists the provider names accepted by the chaos header.

### 2. Create a team key and send a chat request

```powershell
$team = Invoke-RestMethod -Method Post `
  -Uri "$base/api/eval/team" `
  -ContentType 'application/json' `
  -Body '{"rpm":60,"budget_inr":1000,"blocked_topics":[]}'

$key = $team.api_key
$body = '{"model":"auto","messages":[{"role":"user","content":"Reply with one word: hello"}]}'

$chat = Invoke-RestMethod -Method Post `
  -Uri "$base/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body $body

$chat.choices[0].message | ConvertTo-Json -Depth 5
```

The gateway returns an OpenAI-compatible completion. The `auto` model name uses the new team’s routing policy.

### 3. Check provider fallback

```powershell
$chaosBody = '{"model":"auto","messages":[{"role":"user","content":"Unique chaos check 87314. Reply with one word."}]}'

Invoke-RestMethod -Method Post `
  -Uri "$base/v1/chat/completions" `
  -Headers @{
    Authorization = "Bearer $key"
    "X-Tomato-Chaos" = "fail-provider=groq"
  } `
  -ContentType 'application/json' `
  -Body $chaosBody
```

With the default cheapest policy and both providers configured, the response should come from Gemini after Groq is failed for that request.

### 4. Check SSE streaming

`Invoke-WebRequest` preserves the JSON body correctly in Windows PowerShell:

```powershell
$streamBody = '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Count from one to three."}]}'
$stream = Invoke-WebRequest -UseBasicParsing -Method Post `
  -Uri "$base/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body $streamBody

$stream.StatusCode
$stream.Content
```

Expect HTTP 200, SSE `data:` chunks, and a final `data: [DONE]`.

### 5. Check the refund agent and its tool events

The mock orders are `ORD-1001` (delivered) and `ORD-1002` (refunded).

```powershell
$agent = Invoke-RestMethod -Method Post `
  -Uri "$base/agent/refund" `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body '{"order_id":"ORD-1001","message":"Check this order and explain its refund status."}'

$agent | ConvertTo-Json -Depth 10
$agent.tool_events | ConvertTo-Json -Depth 10
```

The response includes a resolution and tool events such as `get_order`. Refund actions are limited to the submitted order ID and require an explicit customer request.

### 6. Check team controls and guardrails

Create disposable teams with the test hook to check policy behavior:

- `{"rpm":1,...}`: the second request with that key should return HTTP 429.
- `{"budget_inr":0.000001,...}`: a request that exceeds the INR budget should return HTTP 429.
- `{"token_budget":1,...}`: a request that exceeds the token budget should return HTTP 429. Provider usage is recorded even when the response is rejected.
- `{"blocked_topics":["refund"],...}`: a request containing “refund” should return HTTP 400.

Repeated identical requests for one team should create a cache hit. Sending the same prompt for a second team should call a provider instead of using the first team’s cached response.

For PII redaction, a synthetic test with a phone, email, Aadhaar-like value, and PAN-like value returned `[PHONE]`, `[EMAIL]`, `[AADHAAR]`, and `[PAN]`. A JSON-schema request returned `{"status":"ok"}`.

### 7. Inspect traces and team spend

Open the [admin UI](https://ckstomatoai.duckdns.org/admin), enter the private admin token, and click **Load platform**. The dashboard shows request/error totals, cache hit rate, p50/p95 trace latency, spend, dropped traces, team usage, and recent traces. Admin APIs require `Authorization: Bearer <ADMIN_TOKEN>`.

Trace, team, prompt, and evaluation data are protected by admin authentication. Do not put the admin token or provider keys in this README or in source control.

### 8. Check prompt evaluation

The live deployment has a `refund-eval` prompt v1/v2 comparison across Groq and Gemini. It completed with four result rows, zero call errors, and 1.0 accuracy on a two-example dataset. This confirms the eval job and worker flow; two examples are only a smoke check, not a reliable quality benchmark.

An authorized admin can inspect reports at `GET /api/admin/evals/jobs/{id}` and prompt versions at `GET /api/admin/prompts/{name}`. A `completed` job should be checked for non-empty result rows.

## Feature status

| Area | Status | Live evidence / limitation |
|---|---|---|
| M1 Gateway | Verified | OpenAI-shaped completion, SSE, bearer team keys, two providers, refund-agent tool events. |
| M2 Routing and resilience | Verified in core path | `model:auto` and the chaos fallback were exercised. The live check did not force provider 429/5xx/timeouts individually. |
| M3 Budgets and limits | Verified | RPM, INR budget, and token budget return 429; rejected provider usage is recorded in team totals and traces. |
| M4 Semantic cache | Partially verified | Exact-repeat cache hit and cross-team isolation were checked live. Embedding similarity behavior was not separately measured in the live walkthrough. |
| M5 Guardrails | Verified in sampled cases | Topic blocking, PII redaction, and valid JSON-schema output were checked. The automatic repair retry was not deliberately forced. |
| M6 Prompts and evals | Verified as a smoke check | `refund-eval` v1/v2 completed on Groq and Gemini with four rows, zero call errors, and 1.0 accuracy on two examples. The dataset is too small to claim broad quality. |
| M7 Observability | Verified | Live traces and team spend appear in the admin dashboard; the trace worker is running. |
| M8 Reference agent | Verified | Refund lookup returned tool events and a resolution using the mock order store. |
| G1 Admin UI | Available | Protected by the private admin token. |
| G2 Load target | Not met | 50 mock-provider streams completed; gateway pre-provider p95 was 67.41 ms versus the 50 ms target. |
| G3 Shadow traffic | Disabled | The code path exists, but the live deployment has `SHADOW_SAMPLE_RATE=0`. |

## AI usage log

| Runtime use | Provider/model setting | What is recorded |
|---|---|---|
| Chat completions, tool selection, and refund-agent responses | `GROQ_MODEL` and `GEMINI_MODEL` | Provider, model, input/output tokens when supplied, latency, fallback/cache flags, and estimated INR cost are written to traces. |
| Semantic-cache embeddings | `EMBED_MODEL` on Gemini | Used for eligible single-turn requests. Embedding-call cost is not currently included in per-request INR trace totals. |
| Prompt evaluations | Both configured chat providers | Each prompt-version/provider row records accuracy, latency, estimated cost, and call-error count. |
| Shadow candidate calls | `SHADOW_PROVIDER` when sampling is enabled | Candidate latency, estimated cost, and similarity go to shadow reports. Shadow is off in the live environment. |

User text is redacted before provider calls. Traces contain request metadata and usage, not raw prompts or model responses.

## Benchmark and remaining gaps

The EC2 host ran 50 concurrent streams using the local mock provider (25 ms simulated provider delay). All 50 streams completed. Measured gateway pre-provider p50 was **42.57 ms** and p95 was **67.41 ms**, so the under-50-ms p95 target was missed by about 17 ms. This was a mock-provider load check, not a live Groq/Gemini benchmark.

Shadow traffic is off in the live deployment. When enabled, it sends sampled non-streaming requests to a candidate provider in the background, keeps the primary response for the user, and records a comparison report. It adds provider calls and cost.

## Known limits

- The deployment has one EC2 host and SQLite storage, with no high-availability failover.
- RPM windows, provider circuit breakers, and team snapshots are in process; multiple gateway replicas would not share this state.
- Stream usage is accounted when the provider supplies usage, typically at completion. A stream can cross a budget before final usage is known.
- Fallback can occur before an SSE response starts. The gateway cannot switch providers after response bytes have been sent.
- Semantic caching is restricted to eligible requests; tool/schema/conversation requests use exact matching.
- Shadow comparison covers non-streaming requests only and is disabled by default.
