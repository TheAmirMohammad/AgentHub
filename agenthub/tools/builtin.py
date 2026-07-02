import ast
import ipaddress
import json
import operator
import subprocess
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx
import psycopg

from agenthub.tools.registry import Tool, ToolContext, ToolError, register

# ---- calculator: AST walk, no eval ----
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
        ast.USub: operator.neg}


def _ev(n: ast.AST) -> float:
    if isinstance(n, ast.Constant) and isinstance(n.value, int | float):
        return n.value
    if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
        a, b = _ev(n.left), _ev(n.right)
        if isinstance(n.op, ast.Pow) and abs(b) > 100:
            raise ToolError("exponent too large")
        return float(_OPS[type(n.op)](a, b))  # type: ignore[operator]
    if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
        return float(_OPS[type(n.op)](_ev(n.operand)))  # type: ignore[operator]
    raise ToolError("unsupported expression")


def calculator(ctx: ToolContext, args: dict[str, Any]) -> Any:
    try:
        return _ev(ast.parse(args["expression"], mode="eval").body)
    except (SyntaxError, ZeroDivisionError, OverflowError) as e:
        raise ToolError(f"cannot evaluate: {type(e).__name__}") from e


# ---- http_get: tenant host allowlist, no redirects, size cap, runner-injected credentials ----
def _blocked_host(host: str) -> bool:
    if host in ("localhost", "") or host.endswith((".internal", ".local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved


def http_get(ctx: ToolContext, args: dict[str, Any]) -> Any:
    u = urlparse(args["url"])
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host:
        raise ToolError("only http(s) urls are allowed")
    if _blocked_host(host) or host not in ctx.policy.get("http_hosts", []):
        raise ToolError(f"egress to {host!r} is not allowed for this tenant")
    headers: dict[str, str] = {}
    secret = None
    cred = ctx.policy.get("http_credentials", {}).get(host)
    if cred:
        secret = ctx.settings.tool_secrets.get(cred)
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
    try:
        with httpx.Client(transport=ctx.http_transport, follow_redirects=False,
                          timeout=ctx.settings.http_timeout_seconds) as c:
            r = c.get(args["url"], headers=headers)
    except httpx.HTTPError as e:
        raise ToolError(f"request failed: {type(e).__name__}") from e
    body = r.text[: ctx.settings.http_max_bytes]
    if secret:
        body = body.replace(secret, "[redacted]")
    return {"status": r.status_code, "body": body}


# ---- sql_query: separate low-privilege role, read-only txn, timeout, row cap ----
def sql_query(ctx: ToolContext, args: dict[str, Any]) -> Any:
    q = args["query"].strip().rstrip(";").strip()
    if ";" in q or q.split(None, 1)[0].lower() not in ("select", "with"):
        raise ToolError("only a single SELECT/WITH statement is allowed")
    s = ctx.settings
    try:
        with psycopg.connect(s.readonly_database_url, autocommit=False) as conn:
            conn.read_only = True
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(s.sql_timeout_ms),))
            cur = conn.execute(q)  # type: ignore[call-overload]
            cols = [d.name for d in cur.description or []]
            rows = cur.fetchmany(s.sql_row_limit)
    except psycopg.Error as e:
        raise ToolError(f"sql error: {type(e).__name__}: {str(e).splitlines()[0]}") from e
    return {"columns": cols, "rows": json.loads(json.dumps(rows, default=str))}


# ---- run_python: container with no network, strict limits ----
def run_python(ctx: ToolContext, args: dict[str, Any]) -> Any:
    s = ctx.settings
    if s.code_tool != "docker":
        raise ToolError("code sandbox is not enabled on this deployment")
    name = f"agenthub-sbx-{uuid.uuid4().hex[:12]}"
    cmd = ["docker", "run", "--rm", "--name", name, "--network", "none", "--memory", "128m",
           "--memory-swap", "128m", "--cpus", "0.5", "--pids-limit", "64", "--read-only",
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534",
           "--tmpfs", "/tmp:size=8m", s.code_image, "python", "-I", "-c", args["code"]]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=s.code_timeout_seconds,
                           check=False)
    except subprocess.TimeoutExpired as e:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        raise ToolError("code timed out") from e
    except FileNotFoundError as e:
        raise ToolError("docker is not available to the worker") from e
    return {"exit_code": p.returncode, "stdout": p.stdout[:2000], "stderr": p.stderr[:2000]}


# ---- issue_refund: side effect on an "external" system, deduplicated by idempotency key ----
def issue_refund(ctx: ToolContext, args: dict[str, Any]) -> Any:
    with ctx.db.tenant(ctx.tenant_id) as c:
        row = c.execute(
            "INSERT INTO ext.refunds (idempotency_key, tenant_id, order_id, amount_cents) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING 1",
            (ctx.idempotency_key, ctx.tenant_id, args["order_id"], args["amount_cents"]),
        ).fetchone()
    return {"refund_id": ctx.idempotency_key, "deduplicated": row is None}


# ---- remember: long-term note with explicit retention ----
def remember(ctx: ToolContext, args: dict[str, Any]) -> Any:
    with ctx.db.tenant(ctx.tenant_id) as c:
        c.execute(
            "INSERT INTO memory_notes (tenant_id, agent_id, run_id, note, expires_at) VALUES "
            "(%s, %s, %s, %s, CASE WHEN %s::int IS NULL THEN NULL "
            "ELSE now() + make_interval(days => %s::int) END)",
            (ctx.tenant_id, ctx.agent_id, ctx.run_id, args["note"],
             ctx.memory_retention_days, ctx.memory_retention_days),
        )
    return "saved"


def _s(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


register(Tool("calculator", "Evaluate an arithmetic expression.",
              _s({"expression": {"type": "string", "maxLength": 200}}, ["expression"]),
              calculator))
register(Tool("http_get", "HTTP GET to an allowlisted host.",
              _s({"url": {"type": "string", "maxLength": 2000}}, ["url"]), http_get, cost_units=2))
register(Tool("sql_query", "Run one read-only SELECT on the sample database.",
              _s({"query": {"type": "string", "maxLength": 2000}}, ["query"]), sql_query,
              cost_units=2))
register(Tool("run_python", "Run Python in a network-less sandbox container.",
              _s({"code": {"type": "string", "maxLength": 5000}}, ["code"]), run_python,
              cost_units=5))
register(Tool("issue_refund", "Refund an order. Requires human approval.",
              _s({"order_id": {"type": "string", "maxLength": 64},
                  "amount_cents": {"type": "integer", "minimum": 1, "maximum": 1_000_000},
                  "reason": {"type": "string", "maxLength": 500}},
                 ["order_id", "amount_cents"]),
              issue_refund, requires_approval=True, side_effecting=True, cost_units=3))
register(Tool("remember", "Store a long-term note for this agent.",
              _s({"note": {"type": "string", "maxLength": 1000}}, ["note"]), remember,
              side_effecting=True))
