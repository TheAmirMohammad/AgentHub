# Benchmarks

Measured by `benchmarks/bench.py` on macOS-27.3-arm64-arm-64bit-Mach-O, Python 3.14.5, Postgres 17 in Docker on the same host, deterministic mock model (so numbers measure the engine and database, not an LLM). Raw: `results.json`.

## Throughput (200 calculator runs = 600 persisted steps per row)

| workers | seconds | runs/s | steps/s |
|---|---|---|---|
| 1 | 3.34 | 60.0 | 179.9 |
| 2 | 1.89 | 105.8 | 317.3 |
| 4 | 1.38 | 144.8 | 434.4 |

## Per-run service time (100 runs, in-process, 3 persisted steps each)

- claim excluded, claim-to-finish: p50 12.3 ms, p95 17.6 ms (mock model is instant, so this is almost entirely Postgres round trips)

## Crash recovery

Worker SIGKILLed after a refund side effect, before recording it. Lease = 3 s. New worker finished the run 3.04 s after the kill; refunds executed: 1 (must be 1).
