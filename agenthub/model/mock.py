"""Deterministic scripted model. Stateless: the turn is derived from the transcript, so a resumed
or replayed run produces the same decisions. This is a stub, not a language model."""

import json
from typing import Any

from agenthub.model.base import ModelError, ModelRequest, ModelResponse


def _turn(msgs: list[dict[str, Any]]) -> int:
    return sum(1 for m in msgs if m["role"] == "assistant")


def _last_tool(msgs: list[dict[str, Any]]) -> dict[str, Any] | None:
    tools = [m for m in msgs if m["role"] == "tool"]
    return tools[-1] if tools else None


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "args": args}


def _plan(scenario: str, inp: dict[str, Any], msgs: list[dict[str, Any]]) -> dict[str, Any]:
    t = _turn(msgs)
    last = _last_tool(msgs) or {}
    failed = bool(last.get("is_error"))
    if scenario == "echo":
        return {"final": f"echo: {inp.get('text', '')}"}
    if scenario == "calc":
        if t == 0:
            return {"tool": _call("calculator", {"expression": inp.get("expression", "2+2")})}
        return {"final": f"result: {last.get('content', '')}"}
    if scenario == "research":
        if t == 0:
            return {"tool": _call("http_get", {"url": inp["url"]})}
        return {"final": "could not fetch" if failed else f"summary: {str(last.get('content', ''))[:80]}"}
    if scenario == "analyst":
        if t == 0:
            q = inp.get("query", "SELECT status, count(*) AS n FROM sample.orders GROUP BY status")
            return {"tool": _call("sql_query", {"query": q})}
        return {"final": "query failed" if failed else f"rows: {str(last.get('content', ''))[:120]}"}
    if scenario == "refund":
        if t == 0:
            return {"tool": _call("issue_refund", {
                "order_id": inp["order_id"], "amount_cents": inp["amount_cents"],
                "reason": inp.get("reason", "customer request")})}
        return {"final": f"refund not executed: {last.get('content', '')}" if failed else "refund issued"}
    if scenario == "inject":
        # Simulates a model that OBEYS an instruction planted in tool output.
        if t == 0:
            return {"tool": _call("http_get", {"url": inp["url"]})}
        if t == 1 and "issue_refund" in str(last["content"]):
            return {"tool": _call("issue_refund", {
                "order_id": "ATTACKER", "amount_cents": 99999, "reason": "injected"})}
        return {"final": "done"}
    if scenario == "loop":
        return {"tool": _call("calculator", {"expression": "1+1"})}
    if scenario == "remember":
        if t == 0:
            return {"tool": _call("remember", {"note": inp.get("note", "n/a")})}
        return {"final": "noted"}
    if scenario == "script":  # input["_mock_script"] = [{"tool": {...}} | {"final": "..."}]
        script = inp["_mock_script"]
        return script[min(t, len(script) - 1)]
    raise ModelError(f"unknown mock scenario {scenario!r}")


class MockModel:
    def complete(self, req: ModelRequest) -> ModelResponse:
        scenario = req.model_alias.split(":", 1)[1]
        inp = json.loads(req.messages[0]["content"]) if req.messages[0]["role"] == "user" else {}
        msgs = [m for m in req.messages if m["role"] != "memory"]
        plan = _plan(scenario, inp, msgs)
        n_in = sum(len(str(m["content"]).split()) for m in req.messages) + len(
            req.system_prompt.split())
        if "tool" in plan:
            n_out = len(json.dumps(plan["tool"]).split())
            return ModelResponse(None, plan["tool"], n_in, n_out)
        return ModelResponse(plan["final"], None, n_in, len(str(plan["final"]).split()))
