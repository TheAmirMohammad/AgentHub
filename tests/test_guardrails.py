"""Hard limits, allowlists, argument validation, and the tools' own boundaries."""
import httpx
import pytest

from agenthub.tools.registry import ToolContext, ToolError


def test_step_limit_stops_runaway_loop(h, tenant):
    ag = h.agent(tenant, "mock:loop", ["calculator"], step_limit=4, budget_units=10_000)
    rid = h.run(tenant, ag)
    h.drain()
    r = h.get(tenant, rid)
    assert r["status"] == "failed" and "step_limit_exceeded" in r["error"]
    assert r["model_steps"] == 4


def test_budget_stops_runaway_cost(h, tenant):
    ag = h.agent(tenant, "mock:loop", ["calculator"], step_limit=100, budget_units=15)
    rid = h.run(tenant, ag)
    h.drain()
    r = h.get(tenant, rid)
    assert r["status"] == "failed" and "budget_exceeded" in r["error"]
    assert r["cost_units"] <= 15 + 5  # overshoot bounded by one model call


def test_tool_not_in_allowlist_is_denied_not_run(h, tenant):
    ag = h.agent(tenant, "mock:refund", ["calculator"])
    rid = h.run(tenant, ag, {"order_id": "o", "amount_cents": 5})
    h.drain()
    r = h.get(tenant, rid)
    assert "not allowed" in r["trace"][1]["error"]
    assert h.refunds(tenant) == 0


def test_invalid_args_rejected_before_execution(h, tenant):
    script = [{"tool": {"name": "issue_refund", "args": {"order_id": "o", "amount_cents": -5}}},
              {"final": "x"}]
    ag = h.agent(tenant, "mock:script", ["issue_refund"])
    rid = h.run(tenant, ag, {"_mock_script": script})
    h.drain()
    r = h.get(tenant, rid)
    assert r["status"] == "succeeded" and "invalid arguments" in r["trace"][1]["error"]
    assert r["approvals"] == [] and h.refunds(tenant) == 0


def test_unknown_tool_and_alias_rejected_at_agent_creation(h, tenant):
    c = h.client
    assert c.post("/agents", json={"name": "x", "system_prompt": "p", "allowed_tools": ["rm_rf"]},
                  headers=tenant.headers).status_code == 422
    assert c.post("/agents", json={"name": "x", "system_prompt": "p", "model_alias": "gpt-9"},
                  headers=tenant.headers).status_code == 422


def test_agent_versions_are_immutable_and_pinned(h, tenant):
    c = h.client
    body = {"name": "v", "system_prompt": "one", "model_alias": "mock:echo"}
    assert c.post("/agents", json=body, headers=tenant.headers).json()["version"] == 1
    aid = c.post("/agents", json={**body, "system_prompt": "two"}, headers=tenant.headers).json()
    assert aid["version"] == 2
    rid = c.post(f"/agents/{aid['id']}/runs", json={"input": {}, "version": 1},
                 headers=tenant.headers).json()["id"]
    assert h.get(tenant, rid)["agent_version"] == 1


@pytest.fixture()
def ctx(h, tenant):
    def f(policy=None, transport=None):
        return ToolContext(h.db, h.s, tenant.id, None, None, None, "k", policy or {}, transport)
    return f


def test_calculator_is_not_eval(ctx):
    from agenthub.tools.builtin import calculator
    assert calculator(ctx(), {"expression": "2**10 + 1"}) == 1025
    for bad in ("__import__('os').system('id')", "2**999999", "1/0"):
        with pytest.raises(ToolError):
            calculator(ctx(), {"expression": bad})


def test_sql_is_read_only_and_scoped_to_sample(ctx):
    from agenthub.tools.builtin import sql_query
    out = sql_query(ctx(), {"query": "SELECT count(*) AS n FROM sample.orders"})
    assert out["columns"] == ["n"] and out["rows"] == [[1000]]
    assert len(sql_query(ctx(), {"query": "SELECT * FROM sample.orders"})["rows"]) == 100  # row cap
    for bad in ("DELETE FROM sample.orders", "SELECT 1; DROP TABLE sample.orders",
                "SELECT * FROM tenants", "SELECT * FROM public.runs",
                "WITH x AS (DELETE FROM sample.orders RETURNING 1) SELECT * FROM x",
                "SELECT pg_sleep(10)"):
        with pytest.raises(ToolError):
            sql_query(ctx(), {"query": bad})


def test_http_egress_policy(ctx):
    from agenthub.tools.builtin import http_get
    pol = {"http_hosts": ["api.example.com"]}
    for url in ("http://evil.com/", "http://127.0.0.1/", "http://localhost/", "file:///etc/passwd",
                "http://169.254.169.254/latest", "http://10.0.0.1/"):
        with pytest.raises(ToolError):
            http_get(ctx(pol), {"url": url})
    # an allowlisted name can't be used to reach private IPs either
    with pytest.raises(ToolError):
        http_get(ctx({"http_hosts": ["127.0.0.1"]}), {"url": "http://127.0.0.1/"})


def test_http_no_redirects_size_cap_and_secret_injection(ctx, h):
    from agenthub.tools.builtin import http_get
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers.get("authorization")
        if req.url.path == "/r":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})
        return httpx.Response(200, text="x" * 500_000 + " tok-123")

    pol = {"http_hosts": ["api.example.com"], "http_credentials": {"api.example.com": "example_token"}}
    c = ctx(pol, httpx.MockTransport(handler))
    c.settings = h.s.model_copy(update={"tool_secrets": {"example_token": "tok-123"}, "http_max_bytes": 1000})
    assert http_get(c, {"url": "https://api.example.com/r"})["status"] == 302  # not followed
    out = http_get(c, {"url": "https://api.example.com/big"})
    assert seen["auth"] == "Bearer tok-123"  # runner injected the credential
    assert len(out["body"]) == 1000


def test_code_sandbox_no_network_and_timeout(ctx, h):
    from agenthub.tools.builtin import run_python
    c = ctx()
    c.settings = h.s.model_copy(update={"code_tool": "docker", "code_timeout_seconds": 5})
    assert run_python(c, {"code": "print(6*7)"})["stdout"].strip() == "42"
    net = run_python(c, {"code": "import socket; socket.create_connection(('1.1.1.1', 53), 2)"})
    assert net["exit_code"] != 0  # --network none
    fs = run_python(c, {"code": "open('/etc/x', 'w')"})
    assert fs["exit_code"] != 0  # read-only root filesystem
    with pytest.raises(ToolError, match="timed out"):
        run_python(c, {"code": "while True: pass"})
    off = ctx()
    with pytest.raises(ToolError, match="not enabled"):
        run_python(off, {"code": "print(1)"})
