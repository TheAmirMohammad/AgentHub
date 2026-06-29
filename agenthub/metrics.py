from prometheus_client import Counter, Gauge, Histogram

RUNS = Counter("agenthub_runs_finished_total", "Runs reaching a terminal state", ["status"])
STEPS = Counter("agenthub_steps_total", "Persisted steps", ["kind"])
TOOL_CALLS = Counter("agenthub_tool_calls_total", "Tool calls", ["tool", "outcome"])
STEP_LATENCY = Histogram("agenthub_step_seconds", "Step latency", ["kind"],
                         buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
APPROVALS = Counter("agenthub_approvals_total", "Approval decisions", ["decision"])
LEASE_LOST = Counter("agenthub_lease_lost_total", "Runs abandoned because the lease was lost")
RUNS_BY_STATUS = Gauge("agenthub_runs", "Runs by current status (sampled by the worker)", ["status"])
HTTP_REQUESTS = Counter("agenthub_http_requests_total", "API requests", ["method", "path", "code"])
