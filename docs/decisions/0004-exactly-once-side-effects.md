# 0004. Side effects: at-least-once execution made effectively-once by idempotency keys

Status: accepted

## Context
A worker can crash after a tool's effect but before the step is recorded. Exactly-once is impossible across two systems; we get effectively-once.

## Decision
- The engine passes every tool `ctx.idempotency_key = "<run_id>:<seq>"`, stable across retries of the same step.
- `issue_refund` writes to `ext.refunds` with `ON CONFLICT (idempotency_key) DO NOTHING` (stand-in for a payment API's `Idempotency-Key`). A retry returns `deduplicated: true` and the engine records the step normally.
- Steps already recorded are never re-run: resume starts at the first missing `seq`.
- Fault injection (`AGENTHUB_FAULT=after_tool_effect`) SIGKILLs the real worker process between effect and record; `tests/test_crash.py` asserts exactly one refund row after restart.

## Consequences
- This only holds if the external system honours the key. A tool for an API without idempotency support must not be marked side-effecting-safe; it needs approval and a reconciliation step.
- Read-only tools may run twice after a crash; harmless by design.
