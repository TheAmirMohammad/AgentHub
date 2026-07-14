import psycopg

from agenthub import metrics  # noqa: F401


def test_long_term_memory_with_retention_and_expiry(h, tenant):
    ag = h.agent(tenant, "mock:remember", ["remember"], memory_retention_days=7)
    h.run(tenant, ag, {"note": "customer prefers email"})
    h.drain()
    with psycopg.connect(h.s.admin_database_url, autocommit=True) as c:
        row = c.execute("SELECT note, expires_at - created_at FROM memory_notes WHERE tenant_id=%s",
                        (tenant.id,)).fetchone()
        assert row[0] == "customer prefers email" and 6.9 < row[1].days + row[1].seconds / 86400 < 7.1
    rid2 = h.run(tenant, ag, {"note": "second"})
    h.drain()
    assert h.get(tenant, rid2)["trace"][0]["request"]["memory"] == ["customer prefers email"]
    with psycopg.connect(h.s.admin_database_url, autocommit=True) as c:
        c.execute("UPDATE memory_notes SET expires_at = now() - interval '1 day'")
    rid3 = h.run(tenant, ag, {"note": "third"})
    h.drain()
    assert h.get(tenant, rid3)["trace"][0]["request"]["memory"] == []  # expired notes not recalled


def test_replay_matches_and_does_not_execute_tools(h, tenant):
    ag = h.agent(tenant, "mock:refund", ["issue_refund"])
    rid = h.run(tenant, ag, {"order_id": "o", "amount_cents": 5})
    h.drain()
    h.client.post(f"/runs/{rid}/approve", json={}, headers=tenant.headers)
    h.drain()
    assert h.refunds(tenant) == 1
    r = h.client.get(f"/runs/{rid}/replay", headers=tenant.headers).json()
    assert r["identical"] is True and len(r["steps"]) == 2
    assert h.refunds(tenant) == 1  # replay did not call the tool again


def test_trace_has_latency_and_cost(h, tenant):
    ag = h.agent(tenant, "mock:calc", ["calculator"])
    rid = h.run(tenant, ag, {"expression": "1+2"})
    h.drain()
    r = h.get(tenant, rid)
    assert [s["kind"] for s in r["trace"]] == ["model", "tool", "model"]
    assert all("latency_ms" in s and "cost_units" in s for s in r["trace"])
    assert r["cost_units"] == sum(s["cost_units"] for s in r["trace"])


def test_cancel_queued_run_never_executes(h, tenant):
    ag = h.agent(tenant, "mock:calc", ["calculator"])
    rid = h.run(tenant, ag, {"expression": "1+2"})
    assert h.client.post(f"/runs/{rid}/cancel", headers=tenant.headers).status_code == 200
    assert h.drain() == []
    assert h.get(tenant, rid)["trace"] == []


def test_healthz_and_metrics(client, h, tenant):
    assert client.get("/healthz").json() == {"status": "ok"}
    h.run(tenant, h.agent(tenant, "mock:echo", []), {"text": "hi"})
    h.drain()
    text = client.get("/metrics").text
    assert "agenthub_steps_total" in text and "agenthub_http_requests_total" in text


def test_openapi_file_is_current(settings):
    import json
    from pathlib import Path

    from agenthub.api import create_app
    on_disk = json.loads((Path(__file__).parent.parent / "openapi.json").read_text())
    assert on_disk == json.loads(json.dumps(create_app(settings).openapi())), "run: uv run agenthub openapi"


def test_evals_all_pass(settings):
    from agenthub.evals import run_all
    bad = [r for r in run_all(settings) if not r["passed"]]
    assert not bad, bad
