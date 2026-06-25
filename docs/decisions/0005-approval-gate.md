# 0005. Human approval is enforced by the engine, outside the model's control

Status: accepted

## Context
A refund-style call must never run without a human decision, whatever the model (or injected text) says.

## Decision
- `Tool.requires_approval` is a property of the tool registry, not of the prompt. The engine, before executing, inserts an `approvals` row (`pending`), moves the run to `waiting_approval`, and releases the lease. Nothing claims such a run.
- `POST /runs/{id}/approve` sets approved/rejected and re-queues. Only on the next step does the engine see an `approved` row for that exact `step_seq` and execute. Rejection is recorded as a tool error the model can read; cancel marks pending approvals `cancelled`.
- The args shown to the approver are the stored args; they are what executes (no re-generation between approval and execution).

## Consequences
- Approval is per call, not per run. Any authenticated user of the tenant can approve; there are no approver roles yet (gap).
