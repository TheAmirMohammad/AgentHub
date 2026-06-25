# 0002. Durable runs: Postgres as the queue and the state, leases with fencing, Redis only as a hint

Status: accepted

## Context
A worker can die at any instruction. A run must resume elsewhere, and two workers must never both advance it.

## Decision
- State is only the `steps` table (`PRIMARY KEY (run_id, seq)`): model and tool steps alternate; a run's position is derived from it. No in-memory state is needed to resume.
- Workers claim with `claim_run()`: `FOR UPDATE SKIP LOCKED` over `queued` runs or `running` runs whose `lease_expires_at` passed. Each step renews the lease.
- Fencing: every write is `UPDATE runs ... WHERE lease_owner = me AND status = 'running'`; a stalled worker that lost its lease gets "lost" and writes nothing (`test_zombie_worker_cannot_write_after_losing_lease`). The duplicate-`seq` primary key is a second barrier.
- Redis `LPUSH`/`BRPOP` only wakes idle workers sooner. Without Redis the poll interval applies. Redis loss costs latency, never correctness.

## Consequences
- Recovery time after a crash is bounded below by the lease (`AGENTHUB_LEASE_SECONDS`); measured in `benchmarks/RESULTS.md`.
- A single tool call longer than the lease can be stolen mid-flight; its side effect is then protected by the idempotency key (ADR-0004). Leases are not heartbeated during a tool call (known gap).
- Postgres as queue caps throughput at what it handles for row locks; fine for this scale, not for 10k runs/s.
