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

## Live demo

- API base URL: <https://ckstomatoai.duckdns.org>
- Health: <https://ckstomatoai.duckdns.org/health>
- Admin UI: <https://ckstomatoai.duckdns.org/admin>

The current demo runs on one Ubuntu EC2 instance using Docker Compose. Caddy terminates HTTPS, and the gateway, Redis, trace worker, and eval worker run as containers on that host. The setup is suitable for a demo, not high availability: SQLite and the containers share a single machine and its attached storage. The instance, storage, outbound traffic, and model-provider calls may use AWS or provider credits; check current account usage and billing. DuckDNS is pointed at the instance's public IPv4 address. If that address changes after stopping and starting EC2, update the DuckDNS record.

### Deploy on AWS EC2

1. Launch an Ubuntu EC2 instance. Select an instance type shown as eligible for your AWS account; this demo was installed on a 2-vCPU instance with about 1 GiB RAM and 20 GiB disk. Create and securely save a `.pem` key pair.
2. In the instance security group, allow SSH (port 22) from your own IP, and HTTP (80) and HTTPS (443) from anywhere. Do not expose gateway port 8000.
3. Create a free DuckDNS subdomain and point its IPv4 address at the instance's public IPv4 address. Keep ports 80 and 443 reachable so Caddy can issue and renew HTTPS certificates.
4. Connect from PowerShell, replacing the hostname if needed:

   ```powershell
   ssh -i "$HOME\Downloads\tomatoai-key.pem" ubuntu@ec2-16-171-160-131.eu-north-1.compute.amazonaws.com
   ```

5. On Ubuntu, install Docker Compose and Git, enable Docker at boot, and add swap on a small-memory instance:

   ```bash
   sudo apt update
   sudo apt install -y docker.io docker-compose-v2 git
   sudo systemctl enable --now docker
   sudo fallocate -l 2G /swapfile
   sudo chmod 600 /swapfile
   sudo mkswap /swapfile
   sudo swapon /swapfile
   grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   ```

   Skip swap creation if `/swapfile` is already active. `Text file busy` or `Device or resource busy` means it is already enabled; verify with `swapon --show`.

6. Clone the repository and create the server-only environment file:

   ```bash
   git clone https://github.com/Vivacity5X/tomatoai.git
   cd tomatoai
   cp .env.example .env
   nano .env
   ```

   Set `DOMAIN` to the DuckDNS hostname, a new strong `ADMIN_TOKEN`, and your provider API keys. Set `ENABLE_TEST_HOOKS=true` if the evaluator needs the required team/provider hooks. Leave `REDIS_URL` blank; Compose supplies the internal Redis URL to the gateway and workers. Keep `.env` on EC2 and out of Git. Rotate any credentials previously pasted into chat or committed by mistake.

7. Build and start the stack:

   ```bash
   sudo docker compose up --build -d
   sudo docker compose ps
   curl https://YOUR-HOSTNAME/health
   ```

   Replace `YOUR-HOSTNAME` with the DuckDNS hostname. Caddy obtains and renews the HTTPS certificate automatically. The app API is at the hostname root; the admin UI is `/admin`.

8. To deploy later commits:

   ```bash
   cd ~/tomatoai
   git pull origin main
   sudo docker compose up -d --build gateway trace-worker eval-worker
   ```

Compose uses `restart: unless-stopped`, and Docker is enabled at boot, so containers restart after an instance reboot. Monitor `sudo docker compose ps`, provider usage, and AWS billing. Do not run `docker compose down -v` unless you intend to delete persisted Redis and SQLite data.

## Try the gateway

Set `$base` to the live deployment or your local server. The deployed URL enables HTTPS:

```powershell
$base = "https://ckstomatoai.duckdns.org"
# For local development instead, use: $base = "http://localhost:8000"
```

Create a team through the test hook. The returned API key is shown once, so keep it private in your current shell:

```powershell
$team = Invoke-RestMethod -Method Post `
  -Uri "$base/api/eval/team" `
  -ContentType 'application/json' `
  -Body '{"name":"support-demo","rpm":60,"budget_inr":1000,"blocked_topics":[]}'

$key = $team.api_key
```

Send an OpenAI-compatible chat request:

```powershell
$body = '{"model":"auto","messages":[{"role":"user","content":"Summarize the refund policy briefly."}]}'

Invoke-RestMethod -Method Post `
  -Uri "$base/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body $body
```

To force Groq to be treated as failed for one request and check fallback:

```powershell
$body = '{"model":"auto","messages":[{"role":"user","content":"Unique chaos check 48291. Reply with one word."}]}'

Invoke-RestMethod -Method Post `
  -Uri "$base/v1/chat/completions" `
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
  -Uri "$base/v1/chat/completions" `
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
  -Uri "$base/agent/refund" `
  -Headers @{ Authorization = "Bearer $key" } `
  -ContentType 'application/json' `
  -Body '{"order_id":"ORD-1001","message":"Check this order and explain its refund status."}'

$lookup | ConvertTo-Json -Depth 10
```

Inspect `tool_events` for `get_order`. To request a mock refund explicitly:

```powershell
$refund = Invoke-RestMethod -Method Post `
  -Uri "$base/agent/refund" `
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
  -Uri "$base/api/admin/prompts/refund-agent/versions" `
  -Headers @{ Authorization = $admin } `
  -ContentType 'application/json' `
  -Body '{"template":"You are a refund assistant. Use order tools and answer briefly. {question}"}'

$job = Invoke-RestMethod -Method Post `
  -Uri "$base/api/admin/evals/jobs" `
  -Headers @{ Authorization = $admin } `
  -ContentType 'application/json' `
  -Body '{"prompt":"refund-agent","dataset":[{"input":"What is the refund status?","expected":"refund"}],"models":["groq","gemini"]}'

do {
  Start-Sleep -Seconds 1
  $result = Invoke-RestMethod -Uri "$base$($job.status_url)" -Headers @{ Authorization = $admin }
} while ($result.status -in @("queued", "running"))

$result | ConvertTo-Json -Depth 10
```

Expect `completed` and one result per saved prompt version and configured provider. In Compose mode, the eval worker consumes the Redis job. In local mode, the gateway runs the background task itself.

The live EC2 deployment completed a `refund-eval` v1/v2 comparison across Groq and Gemini. All four rows had zero call errors and 1.0 accuracy on the two-example dataset. This confirms the eval flow; two examples are only a smoke check, not a robust quality benchmark.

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

Run the 50-stream mock-provider harness locally:

```powershell
uv run python scripts/load_test.py --concurrency 50
```

The harness uses an in-process mock provider with a 25 ms delay, warms each path with 10 streams, and uses no provider credentials. To run it on the EC2 host, use:

```bash
sudo docker compose run --rm gateway python scripts/load_test.py --concurrency 50
```

The latest EC2 run completed all 50 measured streams. Gateway pre-provider p50 was **42.57 ms** and p95 was **67.41 ms**, so it missed the under-50-ms p95 target by about 17 ms. The provider was the local mock, not Groq or Gemini. That run reported 0 dashboard traces because the Compose trace worker wrote to the deployment database while the harness used an isolated database; live traces were separately confirmed in the admin UI. Do not treat the harness's shadow comparison as live shadow traffic.

## Design limits

- Redis Streams and separate trace/eval workers are enabled in Compose mode. The local `uvicorn` mode uses in-process queues.
- Redis queue data uses AOF persistence. Team, key, usage, trace, and report data still use SQLite; this is a reference deployment, not a high-write production database.
- RPM windows, provider circuit breakers, and team snapshots are in process. Multiple gateway replicas do not share this state yet.
- Stream usage is accounted when the provider includes it. Since usage may arrive only at stream completion, a stream can cross a budget before the gateway knows its final usage. Later requests are blocked using updated totals.
- Provider retries and fallback can happen before an SSE response starts. The gateway cannot safely switch providers after it has sent response bytes.
- Shadow comparison is currently limited to non-streaming requests.
- The local 50-stream benchmark currently misses the under-50 ms p95 goal.
