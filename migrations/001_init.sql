-- Tenant isolation: every tenant-owned row carries tenant_id; composite FKs make cross-tenant
-- references impossible; row-level security (RLS) filters on the transaction-local setting
-- app.tenant_id. The app role is NOT the table owner and has NOBYPASSRLS.

CREATE TABLE tenants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE,
    api_key_hash text NOT NULL UNIQUE,
    policy jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE agents (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, name),
    UNIQUE (tenant_id, id)
);

CREATE TABLE agent_versions (
    tenant_id uuid NOT NULL,
    agent_id uuid NOT NULL,
    version int NOT NULL,
    system_prompt text NOT NULL,
    model_alias text NOT NULL,
    allowed_tools jsonb NOT NULL,
    step_limit int NOT NULL CHECK (step_limit BETWEEN 1 AND 100),
    budget_units int NOT NULL CHECK (budget_units > 0),
    memory_retention_days int CHECK (memory_retention_days > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, version),
    FOREIGN KEY (tenant_id, agent_id) REFERENCES agents (tenant_id, id)
);

CREATE TABLE runs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    agent_id uuid NOT NULL,
    agent_version int NOT NULL,
    input jsonb NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','waiting_approval','succeeded','failed','cancelled')),
    output jsonb,
    error text,
    cost_units int NOT NULL DEFAULT 0,
    model_steps int NOT NULL DEFAULT 0,
    lease_owner text,
    lease_expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id),
    FOREIGN KEY (tenant_id, agent_id) REFERENCES agents (tenant_id, id),
    FOREIGN KEY (agent_id, agent_version) REFERENCES agent_versions (agent_id, version)
);
CREATE INDEX runs_claim_idx ON runs (created_at) WHERE status IN ('queued', 'running');

-- Append-only step log: the run's durable state. seq alternates model/tool.
CREATE TABLE steps (
    tenant_id uuid NOT NULL,
    run_id uuid NOT NULL,
    seq int NOT NULL,
    kind text NOT NULL CHECK (kind IN ('model','tool')),
    request jsonb NOT NULL,
    response jsonb,
    error text,
    latency_ms int NOT NULL DEFAULT 0,
    cost_units int NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq),
    FOREIGN KEY (tenant_id, run_id) REFERENCES runs (tenant_id, id)
);

CREATE TABLE approvals (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    run_id uuid NOT NULL,
    step_seq int NOT NULL,
    tool text NOT NULL,
    args jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','cancelled')),
    reason text,
    decided_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, step_seq),
    FOREIGN KEY (tenant_id, run_id) REFERENCES runs (tenant_id, id)
);

CREATE TABLE audit_log (
    id bigserial PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    ts timestamptz NOT NULL DEFAULT now(),
    actor text NOT NULL,
    event text NOT NULL,
    run_id uuid,
    details jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX audit_tenant_idx ON audit_log (tenant_id, id);

CREATE TABLE memory_notes (
    id bigserial PRIMARY KEY,
    tenant_id uuid NOT NULL,
    agent_id uuid NOT NULL,
    run_id uuid,
    note text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    FOREIGN KEY (tenant_id, agent_id) REFERENCES agents (tenant_id, id)
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['agents','agent_versions','runs','steps','approvals','audit_log','memory_notes']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
            USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
            WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
    END LOOP;
END $$;
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenants
    USING (id = nullif(current_setting('app.tenant_id', true), '')::uuid);

-- Least privilege: steps and audit_log are append-only for the app role.
GRANT SELECT ON tenants TO agenthub_app;
GRANT SELECT, INSERT ON agents, agent_versions, steps, approvals, audit_log, memory_notes TO agenthub_app;
GRANT SELECT, INSERT, UPDATE ON runs TO agenthub_app;
GRANT UPDATE ON approvals TO agenthub_app;
GRANT DELETE ON memory_notes TO agenthub_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO agenthub_app;

-- Two narrow SECURITY DEFINER entry points that must see across tenants.
CREATE FUNCTION auth_tenant(p_hash text) RETURNS uuid
    LANGUAGE sql SECURITY DEFINER SET search_path = public AS
$$ SELECT id FROM tenants WHERE api_key_hash = p_hash $$;

-- Claims one queued run, or one whose worker lease expired (crashed worker).
CREATE FUNCTION claim_run(p_owner text, p_lease_seconds int)
    RETURNS TABLE (o_run uuid, o_tenant uuid)
    LANGUAGE sql SECURITY DEFINER SET search_path = public AS
$$
    UPDATE runs r
       SET status = 'running', lease_owner = p_owner,
           lease_expires_at = now() + make_interval(secs => p_lease_seconds),
           updated_at = now()
     WHERE r.id = (SELECT id FROM runs
                    WHERE status = 'queued' OR (status = 'running' AND lease_expires_at < now())
                    ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
    RETURNING r.id, r.tenant_id
$$;
REVOKE ALL ON FUNCTION auth_tenant(text), claim_run(text, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_tenant(text), claim_run(text, int) TO agenthub_app;

-- Stand-in for an external system with its own idempotency-key dedup (see ADR-0004).
CREATE SCHEMA ext;
CREATE TABLE ext.refunds (
    idempotency_key text PRIMARY KEY,
    tenant_id uuid NOT NULL,
    order_id text NOT NULL,
    amount_cents int NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
GRANT USAGE ON SCHEMA ext TO agenthub_app;
GRANT SELECT, INSERT ON ext.refunds TO agenthub_app;

-- Aggregate counts for the worker's Prometheus gauge (needs to see across tenants).
CREATE FUNCTION run_status_counts() RETURNS TABLE (status text, n bigint)
    LANGUAGE sql SECURITY DEFINER SET search_path = public AS
$$ SELECT status, count(*) FROM runs GROUP BY status $$;
REVOKE ALL ON FUNCTION run_status_counts() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION run_status_counts() TO agenthub_app;
