import logging
import signal
import threading
import uuid

from prometheus_client import start_http_server

from agenthub import metrics, queue
from agenthub.config import Settings
from agenthub.db import Db
from agenthub.engine import run_to_pause

log = logging.getLogger("agenthub.worker")


def claim(db: Db, owner: str, lease: int) -> tuple[object, object] | None:
    with db.system() as conn:
        row = conn.execute("SELECT * FROM claim_run(%s, %s)", (owner, lease)).fetchone()
    return (row["o_run"], row["o_tenant"]) if row else None


def sample_gauges(db: Db) -> None:
    with db.system() as conn:
        rows = conn.execute("SELECT * FROM run_status_counts()").fetchall()
    seen = {r["status"]: r["n"] for r in rows}
    for st in ("queued", "running", "waiting_approval", "succeeded", "failed", "cancelled"):
        metrics.RUNS_BY_STATUS.labels(st).set(seen.get(st, 0))


def work_forever(s: Settings, stop: threading.Event | None = None, metrics_port: int | None = None
                 ) -> None:
    stop = stop or threading.Event()
    db = Db(s.database_url, max_size=4)
    r = queue.client(s.redis_url)
    owner = f"worker-{uuid.uuid4().hex[:8]}"
    if metrics_port:
        start_http_server(metrics_port)
    log.info("worker %s started", owner)
    while not stop.is_set():
        try:
            sample_gauges(db)
            got = claim(db, owner, s.lease_seconds)
            if got is None:
                queue.wait(r, s.poll_seconds)
                continue
            res = run_to_pause(db, s, got[0], got[1], owner)
            log.info("run %s -> %s", got[0], res)
        except Exception:  # keep the worker alive; the lease will expire and the run be retried
            log.exception("worker loop error")
            stop.wait(1)
    db.close()


def main(s: Settings) -> None:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    work_forever(s, stop, s.worker_metrics_port)
