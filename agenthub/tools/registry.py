from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from agenthub.config import Settings
from agenthub.db import Db


class ToolError(Exception):
    """Expected, model-visible failure (bad input, blocked egress, timeout)."""


@dataclass
class ToolContext:
    db: Db
    settings: Settings
    tenant_id: Any
    run_id: Any
    agent_id: Any
    memory_retention_days: int | None
    idempotency_key: str  # stable across retries of the same step: "<run_id>:<seq>"
    policy: dict[str, Any]
    http_transport: httpx.BaseTransport | None = None


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    run: Callable[[ToolContext, dict[str, Any]], Any]
    requires_approval: bool = False
    side_effecting: bool = False
    cost_units: int = 1


REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    REGISTRY[tool.name] = tool
    return tool


def get_tool(name: str) -> Tool | None:
    from agenthub.tools import builtin  # noqa: F401  (registers on import)

    return REGISTRY.get(name)


def all_tools() -> dict[str, Tool]:
    from agenthub.tools import builtin  # noqa: F401

    return REGISTRY


def describe(names: list[str]) -> list[dict[str, Any]]:
    reg = all_tools()
    return [{"name": n, "description": reg[n].description, "input_schema": reg[n].schema}
            for n in names if n in reg]
