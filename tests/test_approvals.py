"""DoD #3: a refund-style call is held for approval and never runs without it."""


def _refund_run(h, t, **kw):
    ag = h.agent(t, "mock:refund", ["issue_refund"])
    return h.run(t, ag, {"order_id": "o-1", "amount_cents": 1200})


def test_held_until_approved(h, tenant):
    rid = _refund_run(h, tenant)
    assert h.drain() == ["paused"]
    r = h.get(tenant, rid)
    assert r["status"] == "waiting_approval"
    assert r["approvals"][0]["status"] == "pending" and r["approvals"][0]["tool"] == "issue_refund"
    assert h.refunds(tenant) == 0
    assert h.drain() == []  # nothing claimable while waiting: still no effect
    assert h.refunds(tenant) == 0
    assert h.client.post(f"/runs/{rid}/approve", json={"decision": "approve"}, headers=tenant.headers).status_code == 200
    assert h.drain() == ["done"]
    assert h.refunds(tenant) == 1
    r = h.get(tenant, rid)
    assert r["status"] == "succeeded" and r["output"] == {"text": "refund issued"}
    ev = [e["event"] for e in h.client.get("/audit", headers=tenant.headers).json() if str(e["run_id"]) == rid]
    assert ev.index("approval.requested") < ev.index("approval.approved") < ev.index("tool.side_effect")


def test_rejected_never_runs(h, tenant):
    rid = _refund_run(h, tenant)
    h.drain()
    h.client.post(f"/runs/{rid}/approve", json={"decision": "reject", "reason": "fraud"}, headers=tenant.headers)
    h.drain()
    assert h.refunds(tenant) == 0
    r = h.get(tenant, rid)
    assert r["trace"][1]["error"] == "human approver rejected this action"
    assert "not executed" in r["output"]["text"]


def test_double_approve_and_cancel(h, tenant):
    rid = _refund_run(h, tenant)
    h.drain()
    c = h.client
    assert c.post(f"/runs/{rid}/approve", json={}, headers=tenant.headers).status_code == 200
    assert c.post(f"/runs/{rid}/approve", json={}, headers=tenant.headers).status_code == 409
    rid2 = _refund_run(h, tenant)
    h.drain()
    assert c.post(f"/runs/{rid2}/cancel", headers=tenant.headers).status_code == 200
    assert c.post(f"/runs/{rid2}/approve", json={}, headers=tenant.headers).status_code == 409
    assert h.get(tenant, rid2)["approvals"][0]["status"] == "cancelled"
    h.drain()
    assert h.refunds(tenant) == 1  # only the first (approved) run
