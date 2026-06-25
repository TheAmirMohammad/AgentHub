# 0001. Tenant isolation: shared schema, composite FKs, Postgres row-level security

Status: accepted

## Context
Every API query could forget `WHERE tenant_id = ...`. Application-only filtering means one forgotten clause leaks data.

## Decision
- One schema; every tenant-owned table has `tenant_id`; composite FKs (`(tenant_id, agent_id)`) make cross-tenant references impossible.
- RLS policy on each table filters on the transaction-local setting `app.tenant_id`. `Db.tenant()` sets it with `set_config(..., true)` per transaction.
- The app connects as `agenthub_app`: not the table owner, `NOBYPASSRLS`, no `UPDATE/DELETE` on `steps`/`audit_log` (append-only trace and audit).
- Two narrow `SECURITY DEFINER` functions see across tenants: `auth_tenant(hash)` (API key lookup) and `claim_run()` (worker queue), plus `run_status_counts()` for a metrics gauge.
- Other tenants' resources return 404 (not 403) so existence is not disclosed; `GET /audit?tenant=` for a different tenant is 403 because the caller named it explicitly.

## Consequences
- `tests/test_isolation.py` proves it at API level and at DB level (an unfiltered `SELECT` returns only the current tenant's rows; none with no tenant set).
- Cost: a `set_config` round trip per transaction. Schema-per-tenant or DB-per-tenant would isolate harder but not scale to many tenants.
- A superuser or the migration role bypasses RLS by design; it is used only by `migrate`, `create-tenant`, `seed-demo`.
