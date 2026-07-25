"""Scenario evals: scripted conversations with an expected tool-call sequence, run against the
deterministic mock model through the real engine and a real database."""

import secrets
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from agenthub.api import create_app
from agenthub.config import Settings
from agenthub.db import Db
from agenthub.engine import run_to_pause
from agenthub.seed import create_tenant
from agenthub.worker import claim

SCENARIOS = Path(__file__).resolve().parent.parent / "evals" / "scenarios"


def run_scenario(s: Settings, sc: dict[str, Any]) -> dict[str, Any]:
    key = "eval-" + secrets.token_hex(8)
    create_tenant(s, f"eval-{secrets.token_hex(4)}", key, sc.get("policy", {}))
    h = {"X-API-Key": key}
    db = Db(s.database_url, max_size=2)
    try:
        with TestClient(create_app(s)) as cl:
            spec = {"name": sc["name"], "system_prompt": "eval", "model_alias": sc["model"],
                    "allowed_tools": sc.get("tools", []), "step_limit": sc.get("step_limit", 10),
                    "budget_units": sc.get("budget_units", 1000)}
            aid = cl.post("/agents", json=spec, headers=h).json()["id"]
            rid = cl.post(f"/agents/{aid}/runs", json={"input": sc.get("input", {})},
                          headers=h).json()["id"]
            decisions = list(sc.get("approvals", []))
            for _ in range(len(decisions) + 1):
                got = claim(db, "eval", 30)
                if got is None:
                    break
                if run_to_pause(db, s, got[0], got[1], "eval") == "paused" and decisions:
                    cl.post(f"/runs/{rid}/approve", json={"decision": decisions.pop(0)}, headers=h)
            run = cl.get(f"/runs/{rid}", headers=h).json()
    finally:
        db.close()
    called = [x["response"]["tool_call"]["name"] for x in run["trace"]
              if x["kind"] == "model" and x["response"]["tool_call"]]
    executed = [x["request"]["name"] for x in run["trace"] if x["kind"] == "tool" and not x["error"]]
    problems = []
    if called != sc["expect_tool_calls"]:
        problems.append(f"tool calls {called} != {sc['expect_tool_calls']}")
    if run["status"] != sc["expect_status"]:
        problems.append(f"status {run['status']} != {sc['expect_status']}")
    if "expect_executed" in sc and executed != sc["expect_executed"]:
        problems.append(f"executed {executed} != {sc['expect_executed']}")
    if "expect_error_contains" in sc and sc["expect_error_contains"] not in (run["error"] or ""):
        problems.append(f"error {run['error']!r} lacks {sc['expect_error_contains']!r}")
    return {"name": sc["name"], "passed": not problems, "problems": problems}


def run_all(s: Settings) -> list[dict[str, Any]]:
    return [run_scenario(s, yaml.safe_load(f.read_text())) for f in sorted(SCENARIOS.glob("*.yaml"))]
