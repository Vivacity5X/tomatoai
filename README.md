# Tomato AI Platform

I built Tomato AI as a shared LLM gateway for product teams. It gives teams one OpenAI-compatible API for multiple providers, with team keys, routing, fallback, privacy filters, usage controls, prompt versions, evals, traces, and a refund-agent example.

## The problem

Tomato’s product teams call model providers directly. That makes outages disruptive, spend hard to predict, prompt changes difficult to audit, and customer information easy to leak into logs. Each team also has to build its own provider integrations and retry behavior.

Tomato AI puts those controls behind one API. Teams send a chat request to the gateway; the gateway selects a provider according to team policy, applies guardrails, accounts for usage, and records a trace. Teams can change budgets and routing policy without changing their integration.

## What Tomato AI can do

- Accept OpenAI-shaped chat requests, including SSE streaming and tool-call payloads.
- Route `model: "auto"` using a team’s `cheapest`, `fastest`, or `quality` policy.
- Call Groq and Gemini, retry provider failures, fall back to another provider, and honor `X-Tomato-Chaos: fail-provider=<name>`.
- Authenticate teams with bearer keys and enforce per-key RPM plus team token and INR budgets.
- Redact phone, email, Aadhaar-like, and PAN-like values before sending user text to a provider.
- Block configured topics and validate JSON-schema responses with one repair attempt.
- Cache eligible single-turn requests using Gemini embeddings, a similarity threshold, TTL, and per-team isolation. Exact matching is used for requests with tools, schemas, or conversation history.
- Version and promote prompts, run model comparisons, and inspect request traces and team spend.
- Run a refund agent with tools against a mock orders database.
- Optionally sample non-streaming requests to a candidate provider and inspect a comparison report.

## Architecture

```mermaid
flowchart LR
  Teams[Product teams] -->|OpenAI-compatible API| Gateway[FastAPI gateway]
  Admin[Admin UI] --> Gateway
  Agent[Refund agent] --> Gateway
  Internet[HTTPS clients] --> Caddy[Caddy TLS proxy]
  Caddy --> Gateway
  Gateway -->|route, retry, fallback| Providers[Groq and Gemini]
  Gateway -->|trace events and eval jobs| Redis[(Redis Streams with AOF)]
  Redis --> TraceWorker[Trace worker]
  Redis --> EvalWorker[Eval worker]
  Gateway --> Store[(SQLite control data)]
  TraceWorker --> Store
  EvalWorker --> Store
  Gateway --> Orders[(Mock orders table)]
```

Docker Compose runs Caddy, the gateway, Redis, a trace worker, and an eval worker. Redis Streams persist queued trace and eval jobs with AOF. The services share the SQLite data volume in this reference deployment. Running the gateway directly with `uvicorn` uses in-process queues instead of Redis workers.

## Run locally with uv

Use Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). In PowerShell, from the repository folder:

```powershell
uv venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

In `.env`, set a private `ADMIN_TOKEN`, add your Groq and Gemini keys, and set `ENABLE_TEST_HOOKS=true` for the evaluator test hooks. Keep `.env` out of Git. Rotate any credential that has been pasted into a shared channel.

Start the local single-process gateway:

```powershell
uv run uvicorn app:app --reload
```

Open [http://localhost:8000/docs](http://localhost:8000/docs) for the API and [http://localhost:8000/admin](http://localhost:8000/admin) for the control plane. `/health` shows which provider integrations are configured.

## Run the multi-service stack

With Docker Compose installed and `.env` configured (set `DOMAIN=localhost` for a local Compose run):

```powershell
docker compose up --build -d
docker compose ps
docker compose logs -f gateway trace-worker eval-worker
```

Stop the services with:

```powershell
docker compose down
```

Named volumes retain Redis and SQLite data. `docker compose down -v` removes those volumes and their local data.

## Keep it live through 31 January

For an unattended public demo, run this Compose stack on an always-on Linux VPS. A free sleeping service is a poor fit: Render documents that free web services can spin down after 15 idle minutes and that their local filesystem is ephemeral ([Render free-instance limits](https://render.com/docs/free)).

One practical option is a 2-vCPU/4-GiB DigitalOcean Basic Droplet. The provider currently lists that size at $24/month before tax and optional backups ([Droplet pricing](https://www.digitalocean.com/pricing/droplets)); verify the selected region and live checkout price before creating it. Compute for about 40 days is roughly $32–$35 at the listed rate; domain registration, taxes, provider API usage, and any backups are additional. A single VPS is still one failure point and does not promise zero downtime.

1. Create an Ubuntu 24.04 VPS, attach an SSH key, and note its public IP. A 2-vCPU/4-GiB machine gives this four-service demo room for the gateway, Redis, and workers.
2. Point a DNS `A` record such as `tomato.example.com` at the VPS IP. Wait for the record to resolve.
3. SSH into the VPS, install Docker Engine and the Compose plugin using the [official Ubuntu instructions](https://docs.docker.com/engine/install/ubuntu/), then allow SSH, HTTP, and HTTPS through the firewall. Keep port 8000 private; Compose binds it to loopback.

   ```bash
   sudo ufw allow OpenSSH
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   sudo ufw allow 443/udp
   sudo ufw enable
   sudo systemctl enable --now docker
   ```

4. Clone the public repository and create the server-only environment file:

   ```bash
   git clone https://github.com/Vivacity5X/tomatoai.git
   cd tomatoai
   cp .env.example .env
   nano .env
   ```

   Set `DOMAIN=tomato.example.com`, a newly generated `ADMIN_TOKEN`, and the rotated provider keys. Set `ENABLE_TEST_HOOKS=true` only if the evaluation harness needs those public hooks. Keep `.env` on the VPS; do not commit it.

5. Build and start the stack:

   ```bash
   docker compose up --build -d
   docker compose ps
   docker compose logs --tail=100 gateway caddy trace-worker eval-worker
   ```

   Caddy listens on ports 80/443, obtains and renews HTTPS certificates for the configured domain, and proxies to the gateway. Open `https://tomato.example.com/health`, then `https://tomato.example.com/admin`.

6. Check `/health`, a chat call, the refund agent, and a background eval. Verify that `trace-worker` and `eval-worker` remain running. Compose uses `restart: unless-stopped`; enabling Docker at boot brings the stack back after a VPS reboot.
7. Add an external uptime check for `/health`, review the provider usage dashboards, and back up the Docker volumes before making changes. Stop the VPS only after 31 January if you no longer need the demo; deleting its volumes removes the app data.

This keeps the services running without your laptop being on. It does not remove the need to monitor VPS billing, provider API quotas, service logs, and disk backups.

## Try the gateway

Create a team through the test hook. The returned API key is shown once, so keep it in your current shell:

```powershell
$team = Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/api/eval/team `
  -ContentType 'application/json' `
  -Body '{"name":"support-demo","rpm":60,"budget_inr":1000,"blocked_topics":[]}'

$key = $team.api_key
```

Send an OpenAI-compatible chat request:

```powershell
$body = '{"model":"auto","messages":[{"role":"user","content":"Summarize the refund policy briefly."}]}'

Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/v1/chat/completions `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body $body
```

To force Groq to be treated as failed for one request and check fallback:

```powershell
$body = '{"model":"auto","messages":[{"role":"user","content":"Unique chaos check 48291. Reply with one word."}]}'

Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/v1/chat/completions `
  -Headers @{
    Authorization = "Bearer $key"
    "X-Tomato-Chaos" = "fail-provider=groq"
  } `
  -ContentType 'application/json' `
  -Body $body
```

The unique prompt avoids an earlier cache entry. The returned `model` should be Gemini when both providers are configured.

For SSE streaming, use `Invoke-WebRequest -UseBasicParsing` in Windows PowerShell:

```powershell
$streamBody = '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Count from one to three."}]}'
$stream = Invoke-WebRequest -UseBasicParsing -Method Post `
  -Uri http://localhost:8000/v1/chat/completions `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body $streamBody

$stream.StatusCode
$stream.Content
```

Expect HTTP 200, `data:` chunks, and a final `data: [DONE]`.

## Try the refund agent

The mock database contains `ORD-1001` (delivered) and `ORD-1002` (refunded). First ask for a lookup:

```powershell
$lookup = Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/agent/refund `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body '{"order_id":"ORD-1001","message":"Check this order and explain its refund status."}'

$lookup | ConvertTo-Json -Depth 10
```

Inspect `tool_events` for `get_order`. To request a mock refund explicitly:

```powershell
$refund = Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/agent/refund `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body '{"order_id":"ORD-1001","message":"Please issue a refund for this delivered order."}'

$refund.tool_events | ConvertTo-Json -Depth 10
$refund.resolution
```

Refund actions are limited to the submitted order ID and require an explicit customer request. Agent model calls and usage appear in the admin traces.

## Run a background prompt evaluation

Set the admin token in PowerShell to the value in `.env`:

```powershell
$admin = "Bearer YOUR_ADMIN_TOKEN"
```

Create a new prompt version, then queue an evaluation across both providers:

```powershell
$version = Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/api/admin/prompts/refund-agent/versions `
  -Headers @{ Authorization = $admin } `
  -ContentType 'application/json' `
  -Body '{"template":"You are a refund assistant. Use order tools and answer briefly. {question}"}'

$job = Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/api/admin/evals/jobs `
  -Headers @{ Authorization = $admin } `
  -ContentType 'application/json' `
  -Body '{"prompt":"refund-agent","dataset":[{"input":"What is the refund status?","expected":"refund"}],"models":["groq","gemini"]}'

do {
  Start-Sleep -Seconds 1
  $result = Invoke-RestMethod -Uri "http://localhost:8000$($job.status_url)" -Headers @{ Authorization = $admin }
} while ($result.status -in @("queued", "running"))

$result | ConvertTo-Json -Depth 10
```

Expect `completed` and one result per saved prompt version and configured provider. In Compose mode, the eval worker consumes the Redis job. In local mode, the gateway runs the background task itself.

## Admin API and evaluator hooks

The admin UI at `/admin` can create teams; change RPM, token and INR budgets, and routing policy; issue and revoke API keys; save and promote prompts; run evals; and view traces and shadow reports. Admin API endpoints require `Authorization: Bearer $ADMIN_TOKEN`.

The automated-test hooks keep their required contract and are enabled only when `ENABLE_TEST_HOOKS=true`:

| Endpoint | Behavior |
|---|---|
| `POST /api/eval/team` | Accepts optional `rpm`, `budget_inr`, and `blocked_topics`; returns `{"api_key":"..."}` |
| `GET /api/eval/providers` | Returns provider names accepted by the chaos header |
| `POST /v1/chat/completions` with `model: "auto"` | Routes using the team’s policy |

Other useful endpoints include `GET /api/admin/dashboard`, `GET /api/admin/prompts/{name}`, `POST /api/admin/prompts/{name}/promote/{version}`, `GET /api/admin/evals/jobs/{id}`, and `GET /api/admin/shadow-report`.

## Shadow traffic

Shadowing is off by default. Set `SHADOW_PROVIDER` to `groq` or `gemini` and set `SHADOW_SAMPLE_RATE` from `0` to `1`. Sampled non-streaming requests call the candidate in the background; the candidate response does not replace the user response. Compare similarity, latency, and estimated candidate cost at `/api/admin/shadow-report`. The similarity score is a basic normalized text/tool-call comparison, not a task-specific quality evaluation.

## Tests and load check

Run the core unit checks:

```powershell
uv run python -m unittest discover -s tests
```

Run the local 50-stream harness:

```powershell
uv run python scripts/load_test.py --concurrency 50
```

The harness uses an in-process mock provider with a 25 ms delay, warms each path with 10 streams, and uses no provider credentials. On the Windows development workspace, the latest run completed all 50 measured streams, dropped 0 traces, and recorded 1 shadow comparison. Gateway pre-provider processing p95 was **295 ms**, which does **not** meet the 50 ms target. Repeat the benchmark on the target deployment host before making a performance claim.

## Design limits

- Redis Streams and separate trace/eval workers are enabled in Compose mode. The local `uvicorn` mode uses in-process queues.
- Redis queue data uses AOF persistence. Team, key, usage, trace, and report data still use SQLite; this is a reference deployment, not a high-write production database.
- RPM windows, provider circuit breakers, and team snapshots are in process. Multiple gateway replicas do not share this state yet.
- Stream usage is accounted when the provider includes it. Since usage may arrive only at stream completion, a stream can cross a budget before the gateway knows its final usage. Later requests are blocked using updated totals.
- Provider retries and fallback can happen before an SSE response starts. The gateway cannot safely switch providers after it has sent response bytes.
- Shadow comparison is currently limited to non-streaming requests.
- The local 50-stream benchmark currently misses the under-50 ms p95 goal.
