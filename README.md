# AgentHub

Multi-tenant runtime for LLM agents: versioned agents with tool allowlists, durable runs that survive worker crashes, human approval for risky tool calls, per-run traces and an audit log. FastAPI + Postgres + Redis.

> **No real LLM is wired in.** The model sits behind an adapter and the only implementation is a deterministic scripted mock (`mock:<scenario>`, [ADR-0003](docs/decisions/0003-mock-model-adapter.md)). The runtime, guardrails, crash recovery, approvals and isolation are real and tested; nothing here measures or claims anything about LLM quality. Cost is an abstract unit (about 1 per 10 tokens), not money.

## Problem

Agents call tools that have side effects. The hard part is not the prompt, it is what happens when a worker dies mid-run, a tool output contains an attack, or one tenant looks at another's data. AgentHub is that layer.

## Result (all self-measured, see [benchmarks/RESULTS.md](benchmarks/RESULTS.md))

- Worker SIGKILLed right after a refund took effect and before it was recorded: restarted worker finished the run, **1 refund executed** (lease 3 s, recovery 3.04 s).
- 4 workers: 145 runs/s (434 persisted steps/s) with the mock model on one laptop with Postgres in Docker. This measures the engine plus Postgres, not an LLM.
- Test suite: 32 tests including real `kill -9` tests, DB-level RLS tests and 10 scenario evals.

## Architecture

```mermaid
flowchart LR
  C[client] -->|X-API-Key| API[FastAPI API]
  API -->|tenant-scoped txn, RLS| PG[(Postgres)]
  API -->|LPUSH wake-up| R[(Redis hint)]
  W[worker xN] -->|claim_run: SKIP LOCKED + lease| PG
  R -.->|BRPOP, optional| W
  W --> E[engine: guardrails]
  E -->|ModelRequest| M[model adapter: mock]
  E -->|allowlist, schema, budget, approval| T[tools]
  T --> HTTP[http_get: egress allowlist]
  T --> SQL[sql_query: read-only role]
  T --> CODE[run_python: docker, no network]
  T --> REF[issue_refund: idempotency key]
  API & W --> PROM[Prometheus] --> G[Grafana]
```

Run lifecycle: `queued -> running -> (waiting_approval -> queued -> running)* -> succeeded | failed | cancelled`. The `steps` table (model/tool steps, one row each, `PRIMARY KEY (run_id, seq)`) is the entire run state and also the trace.

## Run it

```bash
docker compose up --build        # db, redis, bootstrap (migrate + demo seed), api, worker, prometheus, grafana
```

The compose stack has not been built in the authoring environment (see Limitations). API :8000 (docs at `/docs`), Prometheus :9090, Grafana :3000 (dashboard "AgentHub"). Demo tenants: `acme` (key `acme-demo-key`, HTTP allowed to `example.com`) and `globex` (`globex-demo-key`, no HTTP). Demo agents in each: `research` (HTTP tool), `data-analyst` (read-only SQL over `sample.customers/orders`), `refund` (approval-gated).

```bash
K='X-API-Key: acme-demo-key'
AID=$(curl -s localhost:8000/agents -H "$K" | python3 -c "import sys,json;print([a['id'] for a in json.load(sys.stdin) if a['name']=='refund'][0])")
RID=$(curl -s -XPOST localhost:8000/agents/$AID/runs -H "$K" -H 'content-type: application/json' \
  -d '{"input":{"order_id":"ord-1","amount_cents":1200}}' | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
curl -s localhost:8000/runs/$RID -H "$K"                      # waiting_approval, nothing refunded
curl -s -XPOST localhost:8000/runs/$RID/approve -H "$K" -H 'content-type: application/json' -d '{"decision":"approve"}'
curl -s localhost:8000/runs/$RID -H "$K"                      # succeeded, full trace
```

Local development (needs a Postgres, e.g. `docker run -d -p 5440:5432 -e POSTGRES_PASSWORD=postgres postgres:17`):

```bash
uv sync
export AGENTHUB_ADMIN_DATABASE_URL=postgresql://postgres:postgres@localhost:5440/agenthub
uv run agenthub migrate && uv run agenthub seed-demo
uv run agenthub serve & uv run agenthub worker
uv run pytest -q && uv run ruff check . && uv run mypy agenthub
uv run agenthub eval              # scenario evals -> evals/results.md
uv run python benchmarks/bench.py # -> benchmarks/RESULTS.md
```

Tests create and drop their own database via `AGENTHUB_TEST_ADMIN_URL` (default `postgresql://postgres:postgres@localhost:5440/postgres`). There is deliberately no skip when it is missing.

## API

`POST /agents` (new immutable version if the name exists) - `GET /agents`, `GET /agents/{id}` - `POST /agents/{id}/runs` - `GET /runs/{id}` (status + trace) - `POST /runs/{id}/approve` (`decision: approve|reject`) - `POST /runs/{id}/cancel` - `GET /runs/{id}/replay` - `GET /audit?tenant=` - `GET /healthz` - `GET /metrics`. Spec: [openapi.json](openapi.json) (a test fails if it is stale).

## Guardrails and traps

| Trap | What is done | Proof |
|---|---|---|
| Duplicate side effects after a crash | idempotency key `<run_id>:<seq>` + steps resume ([ADR-0004](docs/decisions/0004-exactly-once-side-effects.md)) | `tests/test_crash.py` (real SIGKILL) |
| Cross-tenant access | RLS + composite FKs + non-owner role ([ADR-0001](docs/decisions/0001-postgres-rls-tenancy.md)) | `tests/test_isolation.py` |
| Risky call without a human | engine-enforced approval gate ([ADR-0005](docs/decisions/0005-approval-gate.md)) | `tests/test_approvals.py` |
| Prompt injection via tool output | capability containment, not text filters ([ADR-0006](docs/decisions/0006-prompt-injection-defenses.md)) | `tests/test_injection_and_secrets.py` |
| Infinite loops / runaway cost | per-agent `step_limit`, `budget_units`, per-tool cost | `tests/test_guardrails.py`, evals |
| Secrets in model context | tools get credentials from runner config by name (tenant policy maps host to secret name); the model sees none; the secret is scrubbed from tool output; trace/audit asserted secret-free | `test_model_and_trace_never_see_secrets` |
| Dangerous code tool | Docker, no network, read-only, limits, off by default ([ADR-0007](docs/decisions/0007-code-sandbox.md)) | `test_code_sandbox_no_network_and_timeout` |

## Limitations

- No real LLM; the "agent" decisions are scripted. Provider adapters, streaming, real token accounting and per-model pricing are not built.
- Tool calls are not heartbeated: a tool running longer than the lease can be re-run by another worker (protected only by idempotency keys for side-effecting tools).
- Effectively-once holds only for external systems that honour the idempotency key; `ext.refunds` is a local stand-in, not a real payment API.
- Injection containment does not stop misuse of allowed, ungated tools or exfiltration via allowlisted hosts; the HTTP tool does not resolve DNS to catch rebinding to private IPs.
- No approver roles, no API-key rotation, no rate limiting per tenant, tenant creation is CLI-only. API keys are SHA-256 hashed (not salted/slow; they are random high-entropy keys).
- Replay re-asks the model and compares; it does not re-execute tools (by design) and cannot detect tool-side drift.
- `run_python` is not part of the compose stack. Throughput numbers include worker process start-up and were taken once on one machine; treat as order of magnitude.
- `docker compose` was NOT run end to end by the author: the image build hung pulling `ghcr.io/astral-sh/uv` (network). Dockerfile/compose/Grafana JSON are written but unverified; everything else ran against a local `postgres:17` container.
- Recovery time is bounded below by the lease length.

## What next

Real provider adapter with tool-use mapping; lease heartbeats during long tools; approver roles and notifications (webhook); per-tenant rate limits; a gVisor/Firecracker sandbox; replay UI over the trace.

## Layout

`agenthub/` (api, engine, worker, tools, model, db) - `migrations/` - `tests/` - `evals/scenarios/` - `benchmarks/` - `docs/decisions/` - `monitoring/` - `openapi.json`

MIT License.
