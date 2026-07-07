"""DoD #1: kill the worker mid-run; a restarted worker resumes without repeating a completed
side-effecting tool call."""
import time

import psycopg


def _paused_refund(h, tenant):
    ag = h.agent(tenant, "mock:refund", ["issue_refund"])
    rid = h.run(tenant, ag, {"order_id": "o-9", "amount_cents": 500})
    assert h.drain() == ["paused"]
    h.client.post(f"/runs/{rid}/approve", json={}, headers=tenant.headers)
    return rid


def test_sigkill_after_side_effect_before_record(h, tenant):
    rid = _paused_refund(h, tenant)
    p = h.spawn_worker(fault="after_tool_effect")  # SIGKILLs itself right after the refund
    assert p.wait(timeout=30) == -9
    assert h.refunds(tenant) == 1  # the effect happened...
    r = h.get(tenant, rid)
    assert r["status"] == "running" and len(r["trace"]) == 1  # ...but was never recorded
    time.sleep(h.s.lease_seconds + 0.5)  # lease of the dead worker expires
    w = h.spawn_worker()  # a plain restart, no fault
    try:
        r = h.wait_status(tenant, rid, {"succeeded", "failed"})
    finally:
        w.kill()
        w.wait()
    assert r["status"] == "succeeded"
    assert h.refunds(tenant) == 1, "refund executed twice"
    tool_step = r["trace"][1]
    assert tool_step["response"]["result"]["deduplicated"] is True  # key was honoured on retry
    assert tool_step["request"]["idempotency_key"] == f"{rid}:1"
    assert [s["seq"] for s in r["trace"]] == [0, 1, 2]


def test_sigkill_between_steps_resumes_without_rerunning_model(h, tenant):
    ag = h.agent(tenant, "mock:calc", ["calculator"])
    rid = h.run(tenant, ag, {"expression": "6*7"})
    p = h.spawn_worker(fault="after_step:0")
    assert p.wait(timeout=30) == -9
    assert len(h.get(tenant, rid)["trace"]) == 1
    time.sleep(h.s.lease_seconds + 0.5)
    w = h.spawn_worker()
    try:
        r = h.wait_status(tenant, rid, {"succeeded", "failed"})
    finally:
        w.kill()
        w.wait()
    assert "42" in r["output"]["text"]
    assert [s["kind"] for s in r["trace"]] == ["model", "tool", "model"]
    assert r["model_steps"] == 2


def test_zombie_worker_cannot_write_after_losing_lease(h, tenant):
    """Fencing: a worker that stalled past its lease is rejected, not merged."""
    from agenthub.engine import step_once
    from agenthub.worker import claim

    ag = h.agent(tenant, "mock:calc", ["calculator"])
    rid = h.run(tenant, ag, {"expression": "1+1"})
    got = claim(h.db, "zombie", 1)
    assert got is not None
    time.sleep(1.5)
    assert claim(h.db, "usurper", 30) is not None  # lease expired, taken over
    assert step_once(h.db, h.s, got[0], got[1], "zombie") == "lost"
    with psycopg.connect(h.s.admin_database_url) as c:
        assert c.execute("SELECT count(*) FROM steps WHERE run_id=%s", (rid,)).fetchone()[0] == 0
