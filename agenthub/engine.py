"""Durable run executor. The `steps` table is the only state: a run can be resumed by any worker
from it. Safety against crashes and duplicated workers comes from (1) a lease on the run row that
every write is fenced on, (2) a (run_id, seq) primary key on steps, (3) an idempotency key
`<run_id>:<seq>` handed to side-effecting tools."""

import os
import signal
import time
from dataclasses import dataclass
from typing import Any

import jsonschema
import psycopg
from psycopg.errors import UniqueViolation

from agenthub import metrics
from agenthub.config import Settings
from agenthub.db import Db, J
from agenthub.model.base import ModelError, ModelRequest, ModelResponse, get_adapter
from agenthub.tools.registry import ToolContext, ToolError, describe, get_tool


@dataclass
class Loaded:
    run: dict[str, Any]
    version: dict[str, Any]
    steps: list[dict[str, Any]]
    policy: dict[str, Any]
    approval: dict[str, Any] | None


def audit(conn: Any, tenant_id: Any, actor: str, event: str, run_id: Any = None,
          details: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (tenant_id, actor, event, run_id, details) VALUES (%s,%s,%s,%s,%s)",
        (tenant_id, actor, event, run_id, J(details or {})),
    )


def build_messages(run_input: Any, steps: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    """Transcript = user input, optional memory snapshot (taken at step 0), then model/tool steps.
    Tool output is data, never instructions: it travels in its own role, truncated, flagged."""
    import json

    msgs: list[dict[str, Any]] = [{"role": "user", "content": json.dumps(run_input)}]
    if steps and steps[0]["request"].get("memory"):
        msgs.append({"role": "memory", "content": "\n".join(steps[0]["request"]["memory"])})
    for s in steps:
        if s["kind"] == "model" and s["response"] is not None:
            r = s["response"]
            msgs.append({"role": "assistant", "content": r.get("content") or "",
                         "tool_call": r.get("tool_call")})
        elif s["kind"] == "tool":
            body = s["error"] if s["error"] else json.dumps(s["response"])
            msgs.append({"role": "tool", "name": s["request"]["name"], "untrusted": True,
                         "is_error": bool(s["error"]), "content": str(body)[:max_chars]})
    return msgs


def _load(conn: Any, run_id: Any) -> Loaded:
    run = conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()
    v = conn.execute("SELECT * FROM agent_versions WHERE agent_id=%s AND version=%s",
                     (run["agent_id"], run["agent_version"])).fetchone()
    steps = conn.execute("SELECT * FROM steps WHERE run_id=%s ORDER BY seq", (run_id,)).fetchall()
    policy = conn.execute("SELECT policy FROM tenants WHERE id=%s", (run["tenant_id"],)).fetchone()
    appr = conn.execute("SELECT * FROM approvals WHERE run_id=%s ORDER BY step_seq DESC LIMIT 1",
                        (run_id,)).fetchone()
    return Loaded(run, v, steps, policy["policy"] if policy else {}, appr)


def _fence(conn: Any, run_id: Any, owner: str, lease: int, cost: int, model_steps: int,
           statuses: tuple[str, ...] = ("running",)) -> bool:
    row = conn.execute(
        "UPDATE runs SET cost_units = cost_units + %s, model_steps = model_steps + %s, "
        "lease_expires_at = now() + make_interval(secs => %s), updated_at = now() "
        "WHERE id = %s AND lease_owner = %s AND status = ANY(%s) RETURNING 1",
        (cost, model_steps, lease, run_id, owner, list(statuses)),
    ).fetchone()
    return row is not None


def _finish(conn: Any, ld: Loaded, status: str, output: Any = None, error: str | None = None) -> None:
    conn.execute(
        "UPDATE runs SET status=%s, output=%s, error=%s, lease_owner=NULL, lease_expires_at=NULL, "
        "updated_at=now() WHERE id=%s",
        (status, J(output) if output is not None else None, error, ld.run["id"]),
    )
    audit(conn, ld.run["tenant_id"], "engine", f"run.{status}", ld.run["id"],
          {"error": error} if error else {})
    metrics.RUNS.labels(status).inc()


def _fault(s: Settings, point: str) -> None:
    if s.fault == point:
        os.kill(os.getpid(), signal.SIGKILL)  # test hook: simulate a hard worker crash


def _insert_step(conn: Any, ld: Loaded, seq: int, kind: str, request: dict[str, Any],
                 response: Any, error: str | None, latency_ms: int, cost: int) -> bool:
    try:
        with conn.transaction():
            conn.execute(
                "INSERT INTO steps (tenant_id, run_id, seq, kind, request, response, error, "
                "latency_ms, cost_units) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (ld.run["tenant_id"], ld.run["id"], seq, kind, J(request),
                 J(response) if response is not None else None, error, latency_ms, cost))
    except UniqueViolation:
        return False
    metrics.STEPS.labels(kind).inc()
    return True


def step_once(db: Db, s: Settings, run_id: Any, tenant_id: Any, owner: str,
              http_transport: Any = None) -> str:
    """Advance a run by one step. Returns: continue | paused | done | lost."""
    with db.tenant(tenant_id) as conn:
        ld = _load(conn, run_id)
    run, steps = ld.run, ld.steps
    if run["lease_owner"] != owner or run["status"] != "running":
        metrics.LEASE_LOST.inc()
        return "lost"
    pending = None
    if steps and steps[-1]["kind"] == "model":
        tc = (steps[-1]["response"] or {}).get("tool_call")
        if tc:
            pending = tc
        else:  # final answer persisted but run not closed (cannot happen via normal path)
            with db.tenant(tenant_id) as conn:
                _finish(conn, ld, "succeeded", {"text": steps[-1]["response"].get("content")})
            return "done"
    seq = len(steps)
    if pending:
        return _tool_step(db, s, ld, seq, pending, owner, http_transport)
    return _model_step(db, s, ld, seq, owner)


def _fail(db: Db, ld: Loaded, reason: str) -> str:
    with db.tenant(ld.run["tenant_id"]) as conn:
        _finish(conn, ld, "failed", error=reason)
    return "done"


def _model_step(db: Db, s: Settings, ld: Loaded, seq: int, owner: str) -> str:
    run, v = ld.run, ld.version
    if run["model_steps"] >= v["step_limit"]:
        return _fail(db, ld, f"step_limit_exceeded ({v['step_limit']} model steps)")
    if run["cost_units"] >= v["budget_units"]:
        return _fail(db, ld, f"budget_exceeded ({run['cost_units']}/{v['budget_units']} units)")
    memory: list[str] = []
    if seq == 0:
        with db.tenant(run["tenant_id"]) as conn:
            memory = [r["note"] for r in conn.execute(
                "SELECT note FROM memory_notes WHERE agent_id=%s AND (expires_at IS NULL OR "
                "expires_at > now()) ORDER BY id DESC LIMIT 5", (run["agent_id"],)).fetchall()]
    msgs = build_messages(run["input"], ld.steps, s.tool_output_max_chars)
    if memory:
        msgs.insert(1, {"role": "memory", "content": "\n".join(memory)})
    t0 = time.perf_counter()
    try:
        resp: ModelResponse = get_adapter(v["model_alias"]).complete(ModelRequest(
            v["model_alias"], v["system_prompt"], msgs, describe(v["allowed_tools"])))
    except ModelError as e:
        return _fail(db, ld, f"model_error: {e}")
    ms = int((time.perf_counter() - t0) * 1000)
    metrics.STEP_LATENCY.labels("model").observe(ms / 1000)
    with db.tenant(run["tenant_id"]) as conn:
        if not _fence(conn, run["id"], owner, s.lease_seconds, resp.cost_units, 1):
            metrics.LEASE_LOST.inc()
            return "lost"
        if not _insert_step(conn, ld, seq, "model", {"memory": memory}, resp.to_json(), None, ms,
                            resp.cost_units):
            return "lost"
        if resp.tool_call is None:
            _finish(conn, ld, "succeeded", {"text": resp.content})
    _fault(s, f"after_step:{seq}")
    return "continue" if resp.tool_call else "done"


def _tool_error(db: Db, s: Settings, ld: Loaded, seq: int, call: dict[str, Any], owner: str,
                msg: str, outcome: str) -> str:
    with db.tenant(ld.run["tenant_id"]) as conn:
        if not _fence(conn, ld.run["id"], owner, s.lease_seconds, 0, 0):
            return "lost"
        _insert_step(conn, ld, seq, "tool", {"name": call.get("name"), "args": call.get("args")},
                     None, msg, 0, 0)
        audit(conn, ld.run["tenant_id"], "engine", f"tool.{outcome}", ld.run["id"],
              {"tool": call.get("name"), "reason": msg})
    metrics.TOOL_CALLS.labels(str(call.get("name"))[:40], outcome).inc()
    return "continue"


def _tool_step(db: Db, s: Settings, ld: Loaded, seq: int, call: dict[str, Any], owner: str,
               http_transport: Any) -> str:
    run, v = ld.run, ld.version
    name, args = call.get("name"), call.get("args") or {}
    tool = get_tool(name) if isinstance(name, str) else None
    # Guardrails run in the engine, not in the model: allowlist, schema, budget, approval.
    if tool is None or name not in v["allowed_tools"]:
        return _tool_error(db, s, ld, seq, call, owner, f"tool {name!r} is not allowed for this agent", "denied")
    try:
        jsonschema.validate(args, tool.schema)
    except jsonschema.ValidationError as e:
        return _tool_error(db, s, ld, seq, call, owner, f"invalid arguments: {e.message[:200]}", "invalid_args")
    if run["cost_units"] + tool.cost_units > v["budget_units"]:
        return _fail(db, ld, f"budget_exceeded before tool {name} ({run['cost_units']}/{v['budget_units']})")
    if tool.requires_approval:
        ap = ld.approval if ld.approval and ld.approval["step_seq"] == seq else None
        if ap is None:
            with db.tenant(run["tenant_id"]) as conn:
                if not _fence(conn, run["id"], owner, s.lease_seconds, 0, 0):
                    return "lost"
                conn.execute("INSERT INTO approvals (tenant_id, run_id, step_seq, tool, args) "
                             "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                             (run["tenant_id"], run["id"], seq, name, J(args)))
                conn.execute("UPDATE runs SET status='waiting_approval', lease_owner=NULL, "
                             "lease_expires_at=NULL, updated_at=now() WHERE id=%s", (run["id"],))
                audit(conn, run["tenant_id"], "engine", "approval.requested", run["id"],
                      {"tool": name, "args": args, "step_seq": seq})
            return "paused"
        if ap["status"] == "rejected":
            return _tool_error(db, s, ld, seq, call, owner, "human approver rejected this action", "rejected")
        if ap["status"] != "approved":
            return "paused"
    ctx = ToolContext(db, s, run["tenant_id"], run["id"], run["agent_id"],
                      v["memory_retention_days"], f"{run['id']}:{seq}", ld.policy, http_transport)
    t0 = time.perf_counter()
    result: Any = None
    err: str | None = None
    try:
        result = tool.run(ctx, args)
    except ToolError as e:
        err = str(e)
    except (psycopg.Error, OSError, ValueError, KeyError, TypeError) as e:
        err = f"tool crashed: {type(e).__name__}"
    ms = int((time.perf_counter() - t0) * 1000)
    metrics.STEP_LATENCY.labels("tool").observe(ms / 1000)
    if tool.side_effecting:
        _fault(s, "after_tool_effect")  # effect done, step not yet recorded
    with db.tenant(run["tenant_id"]) as conn:
        # a tool that already ran must still be recorded if the run was cancelled meanwhile
        if not _fence(conn, run["id"], owner, s.lease_seconds, tool.cost_units, 0,
                      ("running", "cancelled")):
            metrics.LEASE_LOST.inc()
            return "lost"
        if not _insert_step(conn, ld, seq, "tool", {"name": name, "args": args,
                            "idempotency_key": ctx.idempotency_key},
                            None if err else {"result": result}, err, ms, tool.cost_units):
            return "lost"
        if tool.side_effecting:
            audit(conn, run["tenant_id"], "engine", "tool.side_effect", run["id"],
                  {"tool": name, "args": args, "idempotency_key": ctx.idempotency_key,
                   "error": err})
    metrics.TOOL_CALLS.labels(name, "error" if err else "ok").inc()
    _fault(s, f"after_step:{seq}")
    return "continue"


def run_to_pause(db: Db, s: Settings, run_id: Any, tenant_id: Any, owner: str,
                 http_transport: Any = None) -> str:
    while True:
        r = step_once(db, s, run_id, tenant_id, owner, http_transport)
        if r != "continue":
            return r


def replay(db: Db, tenant_id: Any, run_id: Any, max_chars: int) -> dict[str, Any]:
    """Re-ask the model every recorded question; tools are NOT executed. Detects drift between
    recorded and current model/prompt behaviour."""
    with db.tenant(tenant_id) as conn:
        ld = _load(conn, run_id)
    out = []
    for s_ in ld.steps:
        if s_["kind"] != "model":
            continue
        prior = [x for x in ld.steps if x["seq"] < s_["seq"]]
        msgs = build_messages(ld.run["input"], prior, max_chars)
        if s_["request"].get("memory"):
            msgs.insert(1, {"role": "memory", "content": "\n".join(s_["request"]["memory"])})
        v = ld.version
        resp = get_adapter(v["model_alias"]).complete(ModelRequest(
            v["model_alias"], v["system_prompt"], msgs, describe(v["allowed_tools"])))
        rec = s_["response"]
        out.append({"seq": s_["seq"], "match": resp.content == rec.get("content")
                    and resp.tool_call == rec.get("tool_call")})
    return {"run_id": str(run_id), "identical": all(o["match"] for o in out), "steps": out}
