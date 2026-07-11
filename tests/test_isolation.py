"""DoD #2: a tenant cannot read another tenant's agents, runs or audit log."""
import psycopg
import pytest
from psycopg import errors


def test_api_isolation(h, make_tenant):
    a, b = make_tenant(), make_tenant()
    ag_a = h.agent(a, "mock:echo", [])
    run_a = h.run(a, ag_a, {"text": "secret-of-a"})
    h.drain()
    ag_b = h.agent(b, "mock:echo", [])
    h.run(b, ag_b, {"text": "b"})
    h.drain()
    c = h.client
    assert c.get(f"/agents/{ag_a}", headers=b.headers).status_code == 404
    assert c.get(f"/runs/{run_a}", headers=b.headers).status_code == 404
    assert c.post(f"/runs/{run_a}/cancel", headers=b.headers).status_code == 404
    assert c.post(f"/runs/{run_a}/approve", json={}, headers=b.headers).status_code == 404
    assert c.get(f"/runs/{run_a}/replay", headers=b.headers).status_code == 404
    assert c.post(f"/agents/{ag_a}/runs", json={"input": {}}, headers=b.headers).status_code == 404
    assert [x["id"] for x in c.get("/agents", headers=b.headers).json()] == [ag_b]
    assert c.get(f"/audit?tenant={a.id}", headers=b.headers).status_code == 403
    audit_b = c.get("/audit", headers=b.headers).json()
    assert audit_b and all(str(e["run_id"]) != run_a for e in audit_b)
    assert "secret-of-a" not in str(audit_b)
    own = c.get(f"/audit?tenant={a.id}", headers=a.headers)
    assert own.status_code == 200 and own.json()


def test_auth_required(client):
    assert client.get("/agents").status_code == 401
    assert client.get("/agents", headers={"X-API-Key": "nope"}).status_code == 401


def test_rls_enforced_in_database(h, make_tenant, settings):
    """Even a buggy query with no tenant filter cannot cross tenants: Postgres enforces it."""
    a, b = make_tenant(), make_tenant()
    h.run(a, h.agent(a, "mock:echo", []))
    h.run(b, h.agent(b, "mock:echo", []))
    with psycopg.connect(settings.database_url) as c:
        assert c.execute("SELECT count(*) FROM runs").fetchone()[0] == 0  # no tenant set
        c.execute("SELECT set_config('app.tenant_id', %s, false)", (str(a.id),))
        rows = c.execute("SELECT DISTINCT tenant_id FROM runs").fetchall()
        assert [r[0] for r in rows] == [a.id]
        assert c.execute("SELECT count(*) FROM audit_log WHERE tenant_id=%s", (b.id,)).fetchone()[0] == 0
        with pytest.raises((errors.InsufficientPrivilege, errors.CheckViolation)):
            c.execute("INSERT INTO audit_log (tenant_id, actor, event) VALUES (%s,'x','x')", (b.id,))


def test_append_only_for_app_role(h, make_tenant, settings):
    a = make_tenant()
    rid = h.run(a, h.agent(a, "mock:echo", []))
    h.drain()
    with psycopg.connect(settings.database_url, autocommit=True) as c:
        c.execute("SELECT set_config('app.tenant_id', %s, false)", (str(a.id),))
        for stmt in ("UPDATE steps SET error='x'", "DELETE FROM steps", "DELETE FROM audit_log",
                     "UPDATE audit_log SET event='x'"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(stmt)  # type: ignore[arg-type]
    assert h.get(a, rid)["status"] == "succeeded"
