import math
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


@dataclass
class ModelRequest:
    model_alias: str
    system_prompt: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ModelResponse:
    content: str | None = None
    tool_call: dict[str, Any] | None = None  # {"name": str, "args": dict}
    input_tokens: int = 0
    output_tokens: int = 0

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def cost_units(self) -> int:
        """1 unit per 10 tokens, minimum 1. Abstract units, not currency."""
        return max(1, math.ceil((self.input_tokens + self.output_tokens) / 10))


class ModelError(Exception):
    pass


class ModelAdapter(Protocol):
    def complete(self, req: ModelRequest) -> ModelResponse: ...


def get_adapter(alias: str) -> ModelAdapter:
    """Model aliases resolve here. Only the deterministic mock is implemented (see ADR-0003)."""
    if alias.startswith("mock:"):
        from agenthub.model.mock import MockModel

        return MockModel()
    raise ModelError(f"unknown model alias {alias!r}; available: mock:*")


def check_alias(alias: str) -> None:
    get_adapter(alias)
