# 0006. Prompt injection via tool output: contain capabilities rather than detect text

Status: accepted

## Context
Fetched pages and SQL results are attacker-controlled. Text filters for "ignore previous instructions" are bypassable, so the design assumes the model WILL be fooled.

## Decision (defence in depth, all in the engine)
1. Tool output travels in its own message role, flagged `untrusted: true`, truncated to `tool_output_max_chars`.
2. Allowlist: the model can only call tools in the agent version's `allowed_tools`; anything else is denied and recorded.
3. JSON-schema validation of arguments before execution.
4. Approval gate for consequential tools (ADR-0005): an injected refund call pauses for a human.
5. Hard limits: step limit, budget, per-tool cost (a hijacked loop is bounded).
6. Egress allowlist per tenant for HTTP, no redirects, private/loopback/link-local blocked; SQL tool uses a separate read-only role limited to the `sample` schema.
7. Secrets never enter model context; tool output is scrubbed of the injected secret.

## Consequences
- Tested with a mock model that obeys injected text (`tests/test_injection_and_secrets.py`): the unapproved call cannot cause an effect, an unlisted tool is denied.
- Not solved: injection that persuades the model to misuse an allowed, non-gated tool (e.g. fetch an allowlisted URL or run a read-only query it should not). Data exfiltration through allowed egress hosts remains possible. DNS rebinding (an allowlisted name resolving to a private IP) is not checked.
