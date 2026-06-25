# 0003. A deterministic mock model behind an adapter; no real LLM is wired in

Status: accepted

## Context
No LLM API key or local model is available in the build environment, and evals in CI must be deterministic anyway.

## Decision
- `ModelAdapter.complete(ModelRequest) -> ModelResponse` is the only seam. `get_adapter(alias)` resolves aliases; only `mock:<scenario>` exists.
- The mock is stateless: its decision is a function of the transcript, so a resumed or replayed run decides identically. Scenarios are scripted (calculator, refund, SQL, an "inject" model that obeys instructions planted in tool output, a runaway loop).
- Token counts are word counts; cost units are `ceil(tokens / 10)`, an abstract unit not tied to any price.

## Consequences
- The engine, guardrails, crash recovery and approvals are real and tested; the "agent intelligence" is not. Nothing here says anything about LLM quality.
- Adding a provider = one adapter class plus an alias branch. The tool-call format (`{"name", "args"}`) is provider-neutral; mapping to a provider's tool-use schema lives in the adapter.
