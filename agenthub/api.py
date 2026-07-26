import hashlib
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from agenthub import engine, metrics, queue
from agenthub.config import Settings, get_settings
from agenthub.db import Db, J, one
from agenthub.model.base import ModelError, check_alias
from agenthub.tools.registry import all_tools


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    system_prompt: str = Field(min_length=1, max_length=20000)
    model_alias: str = "mock:echo"
    allowed_tools: list[str] = []
    step_limit: int = Field(10, ge=1, le=100)
    budget_units: int = Field(1000, gt=0, le=1_000_000)
    memory_retention_days: int | None = Field(None, gt=0)


class RunIn(BaseModel):
    input: dict[str, Any] = {}
    version: int | None = None


class DecisionIn(BaseModel):
    decision: str = Field("approve", pattern="^(approve|reject)$")
    reason: str | None = Field(None, max_length=500)


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or get_settings()
    app = FastAPI(title="AgentHub", version="0.1.0",
                  description="Multi-tenant agent runtime: durable runs, guardrails, approvals.")
    state: dict[str, Any] = {}

    def db() -> Db:
        if "db" not in state:
            state["db"] = Db(s.database_url)
            state["redis"] = queue.client(s.redis_url)
        return state["db"]  # type: ignore[no-any-return]

    def tenant(x_api_key: Annotated[str | None, Header()] = None) -> UUID:
        if not x_api_key:
            raise HTTPException(401, "missing X-API-Key")
        with db().system() as c:
            row = c.execute("SELECT auth_tenant(%s) AS t",
                            (hashlib.sha256(x_api_key.encode()).hexdigest(),)).fetchone()
        if not row or row["t"] is None:
            raise HTTPException(401, "invalid API key")
        return row["t"]  # type: ignore[no-any-return]

    T = Annotated[UUID, Depends(tenant)]

    @app.middleware("http")
    async def count(request: Request, call_next: Any) -> Response:
        resp = await call_next(request)
        route = request.scope.get("route")
        metrics.HTTP_REQUESTS.labels(request.method, getattr(route, "path", "unmatched"),
                                     str(resp.status_code)).inc()
        return resp  # type: ignore[no-any-return]

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        with db().system() as c:
            c.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/metrics", tags=["ops"], include_in_schema=False)
    def prom() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/agents", status_code=201, tags=["agents"])
    def create_agent(body: AgentIn, t: T) -> dict[str, Any]:
        """Creates the agent, or a new immutable version if the name already exists."""
        try:
            check_alias(body.model_alias)
        except ModelError as e:
            raise HTTPException(422, str(e)) from e
        unknown = [x for x in body.allowed_tools if x not in all_tools()]
        if unknown:
            raise HTTPException(422, f"unknown tools: {unknown}; available: {sorted(all_tools())}")
        with db().tenant(t) as c:
            c.execute("INSERT INTO agents (tenant_id, name) VALUES (%s,%s) "
                      "ON CONFLICT (tenant_id, name) DO NOTHING", (t, body.name))
            a = one(c.execute("SELECT id FROM agents WHERE name=%s", (body.name,)))
            v = one(c.execute("SELECT coalesce(max(version),0)+1 AS v FROM agent_versions "
                              "WHERE agent_id=%s", (a["id"],)))["v"]
            c.execute("INSERT INTO agent_versions (tenant_id, agent_id, version, system_prompt, "
                      "model_alias, allowed_tools, step_limit, budget_units, memory_retention_days)"
                      " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                      (t, a["id"], v, body.system_prompt, body.model_alias,
                       J(body.allowed_tools), body.step_limit, body.budget_units,
                       body.memory_retention_days))
            engine.audit(c, t, "api", "agent.version_created", None,
                         {"agent_id": str(a["id"]), "version": v})
        return {"id": a["id"], "name": body.name, "version": v}

    @app.get("/agents", tags=["agents"])
    def list_agents(t: T) -> list[dict[str, Any]]:
        with db().tenant(t) as c:
            return c.execute(
                "SELECT a.id, a.name, max(v.version) AS latest_version FROM agents a "
                "JOIN agent_versions v ON v.agent_id = a.id GROUP BY a.id ORDER BY a.name"
            ).fetchall()

    @app.get("/agents/{agent_id}", tags=["agents"])
    def get_agent(agent_id: UUID, t: T) -> dict[str, Any]:
        with db().tenant(t) as c:
            a = c.execute("SELECT id, name FROM agents WHERE id=%s", (agent_id,)).fetchone()
            if a is None:
                raise HTTPException(404, "agent not found")
            a["versions"] = c.execute(
                "SELECT version, model_alias, allowed_tools, step_limit, budget_units, "
                "memory_retention_days, created_at FROM agent_versions WHERE agent_id=%s "
                "ORDER BY version", (agent_id,)).fetchall()
            return a  # type: ignore[no-any-return]

    @app.post("/agents/{agent_id}/runs", status_code=202, tags=["runs"])
    def start_run(agent_id: UUID, body: RunIn, t: T) -> dict[str, Any]:
        with db().tenant(t) as c:
            if not c.execute("SELECT 1 FROM agents WHERE id=%s", (agent_id,)).fetchone():
                raise HTTPException(404, "agent not found")
            ver = body.version or one(c.execute(
                "SELECT max(version) AS v FROM agent_versions WHERE agent_id=%s",
                (agent_id,)))["v"]
            if not c.execute("SELECT 1 FROM agent_versions WHERE agent_id=%s AND version=%s",
                             (agent_id, ver)).fetchone():
                raise HTTPException(404, "agent version not found")
            r = one(c.execute("INSERT INTO runs (tenant_id, agent_id, agent_version, input) "
                              "VALUES (%s,%s,%s,%s) RETURNING id, status",
                              (t, agent_id, ver, J(body.input))))
            engine.audit(c, t, "api", "run.created", r["id"], {"agent_id": str(agent_id),
                                                              "version": ver})
        queue.notify(state.get("redis"))
        return r  # type: ignore[no-any-return]

    def own_run(c: Any, run_id: UUID) -> dict[str, Any]:
        r = c.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
        if not r:
            raise HTTPException(404, "run not found")  # also what other tenants' runs look like
        return r  # type: ignore[no-any-return]

    @app.get("/runs/{run_id}", tags=["runs"])
    def get_run(run_id: UUID, t: T) -> dict[str, Any]:
        with db().tenant(t) as c:
            r = own_run(c, run_id)
            r.pop("lease_owner", None)
            r["trace"] = c.execute(
                "SELECT seq, kind, request, response, error, latency_ms, cost_units, created_at "
                "FROM steps WHERE run_id=%s ORDER BY seq", (run_id,)).fetchall()
            r["approvals"] = c.execute(
                "SELECT id, step_seq, tool, args, status, reason, decided_at FROM approvals "
                "WHERE run_id=%s ORDER BY step_seq", (run_id,)).fetchall()
            return r

    @app.post("/runs/{run_id}/approve", tags=["runs"])
    def decide(run_id: UUID, body: DecisionIn, t: T) -> dict[str, Any]:
        status = "approved" if body.decision == "approve" else "rejected"
        with db().tenant(t) as c:
            own_run(c, run_id)
            ap = c.execute("UPDATE approvals SET status=%s, reason=%s, decided_at=now() "
                           "WHERE run_id=%s AND status='pending' RETURNING step_seq, tool",
                           (status, body.reason, run_id)).fetchone()
            if not ap:
                raise HTTPException(409, "no pending approval for this run")
            c.execute("UPDATE runs SET status='queued', updated_at=now() WHERE id=%s "
                      "AND status='waiting_approval'", (run_id,))
            engine.audit(c, t, "api", f"approval.{status}", run_id,
                         {"tool": ap["tool"], "step_seq": ap["step_seq"], "reason": body.reason})
        metrics.APPROVALS.labels(status).inc()
        queue.notify(state.get("redis"))
        return {"run_id": run_id, "decision": status}

    @app.post("/runs/{run_id}/cancel", tags=["runs"])
    def cancel(run_id: UUID, t: T) -> dict[str, Any]:
        with db().tenant(t) as c:
            own_run(c, run_id)
            r = c.execute("UPDATE runs SET status='cancelled', updated_at=now() WHERE id=%s "
                          "AND status IN ('queued','running','waiting_approval') RETURNING id",
                          (run_id,)).fetchone()
            if not r:
                raise HTTPException(409, "run already finished")
            c.execute("UPDATE approvals SET status='cancelled', decided_at=now() "
                      "WHERE run_id=%s AND status='pending'", (run_id,))
            engine.audit(c, t, "api", "run.cancelled", run_id)
        metrics.RUNS.labels("cancelled").inc()
        return {"run_id": run_id, "status": "cancelled"}

    @app.get("/runs/{run_id}/replay", tags=["runs"])
    def replay(run_id: UUID, t: T) -> dict[str, Any]:
        with db().tenant(t) as c:
            own_run(c, run_id)
        return engine.replay(db(), t, run_id, s.tool_output_max_chars)

    @app.get("/audit", tags=["audit"])
    def get_audit(t: T, tenant: UUID | None = None, limit: int = 100, after: int = 0
                  ) -> list[dict[str, Any]]:
        if tenant is not None and tenant != t:
            raise HTTPException(403, "cannot read another tenant's audit log")
        with db().tenant(t) as c:
            return c.execute(
                "SELECT id, ts, actor, event, run_id, details FROM audit_log WHERE id > %s "
                "ORDER BY id LIMIT %s", (after, max(1, min(limit, 500)))).fetchall()

    return app
