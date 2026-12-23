# Tomato AI Architecture

This document describes the deployed demo architecture, its request flow, persisted data, and the trade-offs behind the implementation. The live deployment uses Docker Compose on one EC2 host.

## Service diagram

```mermaid
flowchart LR
  Client[Product team or judge] -->|HTTPS| Caddy[Caddy TLS proxy]
  Admin[Admin UI] -->|HTTPS| Caddy
  Caddy --> Gateway[FastAPI gateway]
  Gateway -->|route, retry, fallback| Groq[Groq chat API]
  Gateway -->|route, retry, fallback| Gemini[Gemini chat API]
  Gateway -->|embedding request for eligible cacheable prompt| GeminiEmbed[Gemini embedding API]
  Gateway -->|append trace and eval jobs| Redis[(Redis Streams, AOF)]
  Redis --> TraceWorker[Trace worker]
  Redis --> EvalWorker[Eval worker]
  Gateway --> SQLite[(SQLite data volume)]
  TraceWorker --> SQLite
  EvalWorker --> SQLite
  Gateway --> Orders[(Mock orders in SQLite)]
```

Caddy exposes ports 80 and 443 and proxies to the gateway. The gateway listens on container port 8000; Compose binds it to loopback on the host. Redis and the three application-facing services run as separate containers but share one EC2 machine.

## Request path

1. The gateway validates the bearer key and resolves the team, routing policy, budgets, and blocked-topic list.
2. It checks team RPM and budget state, redacts PII-like patterns, and applies blocked-topic rules.
3. Eligible requests check the team-scoped exact cache and semantic cache. Requests with tools, a schema, or conversation history use exact matching only.
4. The router chooses a configured provider by policy. Provider failures can trigger retry, backoff, and fallback. The chaos header can mark one provider failed for the request.
5. For non-streaming responses, the gateway accounts for provider token usage and estimated INR cost, applies schema validation/repair if requested, and returns an OpenAI-shaped response.
6. For streams, the gateway opens the provider stream, filters private reasoning fields, forwards SSE chunks, and accounts usage when provider usage becomes available at completion.
7. The gateway appends trace events to Redis. The trace worker writes them to SQLite outside the response path. Eval jobs use a separate Redis stream and eval worker.

The refund agent calls the same gateway with tools. Its `get_order` and refund action use the mock `orders` table; refund actions require an explicit request and are limited to the requested order ID.

## Data model

| Table | Key fields | Purpose / relationship |
|---|---|---|
| `teams` | `id`, `name`, `rpm`, `budget_inr`, `token_budget`, `blocked_topics`, `policy`, `spent`, `tokens` | Team controls and aggregate usage. |
| `keys` | `hash`, `team_id`, `created` | Stores hashed bearer keys; many keys can belong to one team. Raw issued keys are returned once. |
| `traces` | `id`, `team_id`, `provider`, `model`, token counts, cost, latency, cache/fallback flags, error, created | One row per observed request or cache hit; references a team. Does not store raw prompt or response content. |
| `cache` | `team_id`, `key`, response, created, embedding, scope | Team-scoped exact and semantic cache entries. Primary key is `(team_id, key)`. |
| `prompts` | `(name, version)`, `template`, `active` | Versioned prompt templates; a name can have multiple versions. |
| `eval_jobs` | `id`, `name`, status, payload, result, error, timestamps | Background evaluation job state and report payload. |
| `eval_runs` | `id`, `name`, result, created | Completed evaluation reports. |
| `shadow_reports` | `id`, team, primary/candidate provider, similarity, latencies, candidate cost, error | Results from sampled shadow calls. |
| `orders` | `id`, `customer`, `status`, `amount` | Mock order records used by the refund agent. |

Redis stores background work in `tomato:traces` and `tomato:eval-jobs` streams. Workers acknowledge and delete processed entries. Redis persistence uses append-only file (AOF) with `appendfsync everysec`. SQLite persists through the `tomato_data` Docker volume.

## State ownership

| State | Location | Implication |
|---|---|---|
| Teams, hashed API keys, usage totals, prompts, traces, eval reports, mock orders | SQLite volume | Durable across container restarts on the EC2 host; not replicated across hosts. |
| Trace and eval work | Redis Streams | Decouples workers from the request path; Redis and workers are still on the same host. |
| RPM windows, circuit-breaker state, team/key snapshots | Gateway process memory | Fast on one gateway process; not shared if multiple gateway replicas are added. |
| Cache entries | SQLite, scoped by team | Simple and isolated for this demo; not a distributed vector database. |
| Provider credentials and admin secret | Private `.env` on EC2 | Not stored in source control. `.env.example` contains placeholders only. |

## Trade-offs and limits

| Choice | Benefit | Cost / limit |
|---|---|---|
| One EC2 host with Compose | Low setup complexity; gateway, Redis, and workers stay together. | Single failure point; no horizontal scaling or automatic host failover. |
| SQLite for control data and traces | Small footprint and easy inspection for a demo. | Write concurrency and scale are limited; a host/storage loss affects all persisted data. |
| Redis Streams for async jobs | Gateway can enqueue traces/evals without waiting for SQLite worker writes. | Redis is a single container on the same host; AOF is not a managed HA queue. |
| In-memory RPM and circuit breakers | Low-latency request checks. | State is process-local and resets on restart; replicas would enforce limits independently. |
| Restricted semantic cache eligibility | Reduces risk of serving a semantically similar answer for tool, schema, or multi-turn requests. | Those request shapes only get exact matching or no semantic hit. |
| Streaming usage at completion | Supports provider SSE without blocking on a final usage estimate. | A stream can cross the budget before final usage is known. Provider fallback is only possible before response bytes are sent. |
| Two-example live eval smoke set | Confirms prompt versions, worker, provider calls, and report rows are wired end-to-end. | Too small to establish model quality or statistical confidence. |
| Shadow traffic off by default | Avoids extra provider spend and duplicate processing. | No live candidate-versus-primary shadow report until deliberately enabled. |

The deployed 50-stream mock-provider benchmark completed all 50 streams. Gateway pre-provider p95 was 67.41 ms, above the 50 ms goal. The benchmark is not a live-provider latency measurement. See the [README benchmark section](README.md#benchmark-and-remaining-gaps) for the observed values and judge walkthrough.
