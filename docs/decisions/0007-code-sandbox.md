# 0007. Code tool: one-shot Docker container, off by default

Status: accepted

## Context
Running model-written code on the worker host is unacceptable.

## Decision
`run_python` runs `docker run --rm --network none --memory 128m --cpus 0.5 --pids-limit 64 --read-only --cap-drop ALL --no-new-privileges --user 65534` with a wall-clock timeout (container force-removed on expiry). It is disabled unless `AGENTHUB_CODE_TOOL=docker`.

## Consequences
- Needs Docker access from the worker (e.g. mounting the Docker socket), which is itself a privilege; compose therefore leaves it off. A gVisor/Firecracker runtime would be the next step.
- `tests/test_guardrails.py::test_code_sandbox_no_network_and_timeout` runs it for real (output, no network, read-only fs, timeout). It is not exercised through the compose stack.
