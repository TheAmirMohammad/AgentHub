"""Self-measured benchmarks. Run: uv run python benchmarks/bench.py  (needs Postgres, see README).
Writes benchmarks/results.json and benchmarks/RESULTS.md. Nothing here is estimated."""

import json
import os
import platform
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agenthub.api import create_app
from agenthub.config import Settings
from agenthub.migrate import migrate
from agenthub.seed import create_tenant

ADMIN = os.environ.get("AGENTHUB_TEST_ADMIN_URL", "postgresql://postgres:postgres@localhost:5440/postgres")
OUT = Path(__file__).parent
N_RUNS = 200
LEASE = 3


def settings(db: str) -> Settings:
    def dsn(u: str, p: str) -> str:
        return make_conninfo(ADMIN, dbname=db, user=u, password=p)
    return Settings(database_url=dsn("agenthub_app", "agenthub_app"),
                    readonly_database_url=dsn("agenthub_ro", "agenthub_ro"),
                    admin_database_url=make_conninfo(ADMIN, dbname=db), redis_url=None,
                    lease_seconds=LEASE, poll_seconds=0.05)


def worker(s: Settings, fault: str | None = None) -> subprocess.Popen[bytes]:
    env = {**os.environ, "AGENTHUB_DATABASE_URL": s.database_url,
           "AGENTHUB_READONLY_DATABASE_URL": s.readonly_database_url,
           "AGENTHUB_ADMIN_DATABASE_URL": s.admin_database_url, "AGENTHUB_POLL_SECONDS": "0.05",
           "AGENTHUB_LEASE_SECONDS": str(LEASE), "AGENTHUB_WORKER_METRICS_PORT": "0"}
    env.pop("AGENTHUB_FAULT", None)
    if fault:
        env["AGENTHUB_FAULT"] = fault
    return subprocess.Popen([sys.executable, "-m", "agenthub.cli", "worker"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fresh_db() -> tuple[str, Settings]:
    name = f"agenthub_bench_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    s = settings(name)
    migrate(s)
    return name, s


def drop(name: str) -> None:
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def throughput(n_workers: int) -> dict[str, float]:
    """N calc runs (model step -> tool step -> model step = 3 persisted steps each)."""
    name, s = fresh_db()
    try:
        create_tenant(s, "bench", "bench-key", {})
        h = {"X-API-Key": "bench-key"}
        with TestClient(create_app(s)) as cl:
            aid = cl.post("/agents", json={"name": "c", "system_prompt": "p", "model_alias": "mock:calc",
                                           "allowed_tools": ["calculator"]}, headers=h).json()["id"]
            ids = [cl.post(f"/agents/{aid}/runs", json={"input": {"expression": "6*7"}},
                           headers=h).json()["id"] for _ in range(N_RUNS)]
            ws = [worker(s) for _ in range(n_workers)]
            t0 = time.time()
            with psycopg.connect(s.admin_database_url) as c:
                while c.execute("SELECT count(*) FROM runs WHERE status='succeeded'").fetchone()[0] < N_RUNS:  # type: ignore[index]
                    time.sleep(0.05)
                    c.rollback()
                    if time.time() - t0 > 300:
                        raise RuntimeError("timeout")
                dt = time.time() - t0
            for w in ws:
                w.kill()
                w.wait()
        assert len(ids) == N_RUNS
        return {"workers": n_workers, "runs": N_RUNS, "seconds": round(dt, 2),
                "runs_per_sec": round(N_RUNS / dt, 1),
                "steps_per_sec": round(3 * N_RUNS / dt, 1)}
    finally:
        drop(name)


def step_latency() -> dict[str, float]:
    name, s = fresh_db()
    try:
        with psycopg.connect(s.admin_database_url):
            pass
        create_tenant(s, "bench", "bench-key", {})
        h = {"X-API-Key": "bench-key"}
        with TestClient(create_app(s)) as cl:
            aid = cl.post("/agents", json={"name": "c", "system_prompt": "p", "model_alias": "mock:calc",
                                           "allowed_tools": ["calculator"]}, headers=h).json()["id"]
            for _ in range(100):
                cl.post(f"/agents/{aid}/runs", json={"input": {"expression": "1+1"}}, headers=h)
            from agenthub.db import Db
            from agenthub.engine import run_to_pause
            from agenthub.worker import claim
            db = Db(s.database_url, max_size=2)
            per_run = []
            while (g := claim(db, "b", 30)) is not None:
                t0 = time.perf_counter()
                run_to_pause(db, s, g[0], g[1], "b")
                per_run.append((time.perf_counter() - t0) * 1000)
            db.close()
        return {"runs": 100, "run_ms_p50": round(statistics.median(per_run), 1),
                "run_ms_p95": round(pct(per_run, 0.95), 1)}
    finally:
        drop(name)


def recovery() -> dict[str, float]:
    """Worker SIGKILLed right after a refund's side effect; time until the run is succeeded on a
    freshly started worker. Dominated by the lease (LEASE seconds) by design."""
    name, s = fresh_db()
    try:
        create_tenant(s, "bench", "bench-key", {})
        h = {"X-API-Key": "bench-key"}
        with TestClient(create_app(s)) as cl:
            aid = cl.post("/agents", json={"name": "r", "system_prompt": "p", "model_alias": "mock:refund",
                                           "allowed_tools": ["issue_refund"]}, headers=h).json()["id"]
            rid = cl.post(f"/agents/{aid}/runs", json={"input": {"order_id": "o", "amount_cents": 5}},
                          headers=h).json()["id"]
            w = worker(s)
            while cl.get(f"/runs/{rid}", headers=h).json()["status"] != "waiting_approval":
                time.sleep(0.05)
            w.kill()
            w.wait()
            cl.post(f"/runs/{rid}/approve", json={}, headers=h)
            crasher = worker(s, fault="after_tool_effect")
            crasher.wait(timeout=30)
            t_dead = time.time()
            w2 = worker(s)
            while cl.get(f"/runs/{rid}", headers=h).json()["status"] != "succeeded":
                time.sleep(0.05)
            dt = time.time() - t_dead
            w2.kill()
            w2.wait()
        with psycopg.connect(s.admin_database_url) as c:
            n = c.execute("SELECT count(*) FROM ext.refunds").fetchone()[0]  # type: ignore[index]
        return {"lease_seconds": LEASE, "recovery_seconds": round(dt, 2), "refunds_executed": n}
    finally:
        drop(name)


def main() -> None:
    res = {"env": {"machine": platform.platform(), "python": platform.python_version(),
                   "postgres": "postgres:17 in Docker, same host", "mock_model": True,
                   "date": time.strftime("%Y-%m-%d")},
           "throughput": [throughput(n) for n in (1, 2, 4)],
           "latency": step_latency(), "recovery": recovery()}
    (OUT / "results.json").write_text(json.dumps(res, indent=2) + "\n")
    t = res["throughput"]
    md = ["# Benchmarks", "", (f"Measured by `benchmarks/bench.py` on {res['env']['machine']}, "
          f"Python {res['env']['python']}, Postgres 17 in Docker on the same host, deterministic mock "
          "model (so numbers measure the engine and database, not an LLM). Raw: `results.json`."), "",
          "## Throughput (200 calculator runs = 600 persisted steps per row)", "",
          "| workers | seconds | runs/s | steps/s |", "|---|---|---|---|"]
    md += [f"| {x['workers']} | {x['seconds']} | {x['runs_per_sec']} | {x['steps_per_sec']} |" for x in t]
    L = res["latency"]
    md += ["", "## Per-run service time (100 runs, in-process, 3 persisted steps each)", "",
           (f"- claim excluded, claim-to-finish: p50 {L['run_ms_p50']} ms, p95 {L['run_ms_p95']} ms "
           "(mock model is instant, so this is almost entirely Postgres round trips)"), "",
           "## Crash recovery", "",
           (f"Worker SIGKILLed after a refund side effect, before recording it. Lease = "
           f"{res['recovery']['lease_seconds']} s. New worker finished the run "
           f"{res['recovery']['recovery_seconds']} s after the kill; refunds executed: "
           f"{res['recovery']['refunds_executed']} (must be 1)."), ""]
    (OUT / "RESULTS.md").write_text("\n".join(md))
    print("\n".join(md))


if __name__ == "__main__":
    main()
