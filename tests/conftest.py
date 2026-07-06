import hashlib
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agenthub.api import create_app
from agenthub.config import Settings
from agenthub.db import Db
from agenthub.engine import run_to_pause
from agenthub.migrate import migrate
from agenthub.seed import create_tenant
from agenthub.worker import claim

ADMIN = os.environ.get("AGENTHUB_TEST_ADMIN_URL", "postgresql://postgres:postgres@localhost:5440/postgres")


def _settings(dbname: str, **kw: Any) -> Settings:
    def dsn(user: str, pw: str) -> str:
        return make_conninfo(ADMIN, dbname=dbname, user=user, password=pw)

    admin_user = make_conninfo(ADMIN, dbname=dbname)
    return Settings(database_url=dsn("agenthub_app", "agenthub_app"),
                    readonly_database_url=dsn("agenthub_ro", "agenthub_ro"),
                    admin_database_url=admin_user, redis_url=None, lease_seconds=2,
                    poll_seconds=0.2, **kw)


@pytest.fixture(scope="session")
def settings() -> Iterator[Settings]:
    # No skip on purpose: a missing database must fail loudly, not silently pass.
    name = f"agenthub_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    s = _settings(name)
    migrate(s)
    yield s
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def db(settings: Settings) -> Iterator[Db]:
    d = Db(settings.database_url)
    yield d
    d.close()


@pytest.fixture(scope="session")
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as c:
        yield c


class Tenant:
    def __init__(self, s: Settings, name: str, policy: dict[str, Any]) -> None:
        self.name, self.key = name, f"key-{name}"
        create_tenant(s, name, self.key, policy)
        self.headers = {"X-API-Key": self.key}
        with psycopg.connect(s.admin_database_url) as c:
            self.id = c.execute("SELECT id FROM tenants WHERE name=%s", (name,)).fetchone()[0]  # type: ignore[index]


@pytest.fixture()
def make_tenant(settings: Settings) -> Any:
    def f(policy: dict[str, Any] | None = None) -> Tenant:
        return Tenant(settings, f"t{uuid.uuid4().hex[:8]}", policy or {})
    return f


@pytest.fixture()
def tenant(make_tenant: Any) -> Tenant:
    return make_tenant({"http_hosts": ["api.example.com"], "http_credentials": {
        "api.example.com": "example_token"}})


class Helper:
    def __init__(self, s: Settings, db: Db, client: TestClient) -> None:
        self.s, self.db, self.client = s, db, client

    def agent(self, t: Tenant, model: str, tools: list[str], **kw: Any) -> str:
        body = {"name": f"a{uuid.uuid4().hex[:6]}", "system_prompt": "p", "model_alias": model,
                "allowed_tools": tools, **kw}
        r = self.client.post("/agents", json=body, headers=t.headers)
        assert r.status_code == 201, r.text
        return str(r.json()["id"])

    def run(self, t: Tenant, agent_id: str, inp: dict[str, Any] | None = None) -> str:
        r = self.client.post(f"/agents/{agent_id}/runs", json={"input": inp or {}},
                             headers=t.headers)
        assert r.status_code == 202, r.text
        return str(r.json()["id"])

    def drain(self, transport: httpx.BaseTransport | None = None, owner: str = "test") -> list[str]:
        out = []
        while (got := claim(self.db, owner, self.s.lease_seconds)) is not None:
            out.append(run_to_pause(self.db, self.s, got[0], got[1], owner, transport))
        return out

    def get(self, t: Tenant, run_id: str) -> dict[str, Any]:
        r = self.client.get(f"/runs/{run_id}", headers=t.headers)
        assert r.status_code == 200, r.text
        return dict(r.json())

    def refunds(self, t: Tenant) -> int:
        with psycopg.connect(self.s.admin_database_url) as c:
            return int(c.execute("SELECT count(*) FROM ext.refunds WHERE tenant_id=%s",
                                 (t.id,)).fetchone()[0])  # type: ignore[index]

    def spawn_worker(self, fault: str | None = None) -> subprocess.Popen[bytes]:
        env = {**os.environ, "AGENTHUB_DATABASE_URL": self.s.database_url,
               "AGENTHUB_READONLY_DATABASE_URL": self.s.readonly_database_url,
               "AGENTHUB_ADMIN_DATABASE_URL": self.s.admin_database_url,
               "AGENTHUB_LEASE_SECONDS": str(self.s.lease_seconds),
               "AGENTHUB_POLL_SECONDS": "0.2", "AGENTHUB_WORKER_METRICS_PORT": "0"}
        env.pop("AGENTHUB_REDIS_URL", None)
        env.pop("AGENTHUB_FAULT", None)
        if fault:
            env["AGENTHUB_FAULT"] = fault
        return subprocess.Popen([sys.executable, "-m", "agenthub.cli", "worker"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait_status(self, t: Tenant, run_id: str, want: set[str], timeout: float = 30) -> dict[str, Any]:
        end = time.time() + timeout
        while time.time() < end:
            r = self.get(t, run_id)
            if r["status"] in want:
                return r
            time.sleep(0.2)
        raise AssertionError(f"run {run_id} never reached {want}: {self.get(t, run_id)['status']}")


@pytest.fixture()
def h(settings: Settings, db: Db, client: TestClient) -> Helper:
    with psycopg.connect(settings.admin_database_url, autocommit=True) as c:
        # tests share one DB: park leftovers so each test's drain() only sees its own runs
        c.execute("UPDATE runs SET status='cancelled' WHERE status IN ('queued','running')")
    return Helper(settings, db, client)


def key_hash(k: str) -> str:
    return hashlib.sha256(k.encode()).hexdigest()
