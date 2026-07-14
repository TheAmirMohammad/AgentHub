import argparse
import json
import logging
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agenthub.config import Settings, get_settings


def ensure_database(s: Settings) -> None:
    d = conninfo_to_dict(s.admin_database_url)
    name = str(d["dbname"])
    with psycopg.connect(make_conninfo(s.admin_database_url, dbname="postgres"),
                         autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
            c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def main() -> None:
    p = argparse.ArgumentParser(prog="agenthub")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker")
    ct = sub.add_parser("create-tenant")
    ct.add_argument("name")
    ct.add_argument("api_key")
    sub.add_parser("seed-demo")
    sub.add_parser("eval")
    sub.add_parser("openapi")
    a = p.parse_args()
    s = get_settings()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if a.cmd == "migrate":
        from agenthub.migrate import migrate
        ensure_database(s)
        migrate(s)
    elif a.cmd == "serve":
        import uvicorn
        uvicorn.run("agenthub.api:create_app", factory=True, host=a.host, port=a.port)
    elif a.cmd == "worker":
        from agenthub.worker import main as wmain
        wmain(s)
    elif a.cmd == "create-tenant":
        from agenthub.seed import create_tenant
        create_tenant(s, a.name, a.api_key, {})
    elif a.cmd == "seed-demo":
        from agenthub.seed import seed_demo
        print(json.dumps(seed_demo(s), indent=2))
    elif a.cmd == "eval":
        from agenthub.evals import run_all
        res = run_all(s)
        lines = ["# Scenario eval results", "",
                 "Mock model, real engine, real Postgres. Regenerate: `uv run agenthub eval`.", "",
                 "| scenario | result | problems |", "|---|---|---|"]
        lines += [f"| {r['name']} | {'PASS' if r['passed'] else 'FAIL'} | {'; '.join(r['problems'])} |"
                  for r in res]
        out = Path(__file__).resolve().parent.parent / "evals" / "results.md"
        out.write_text("\n".join(lines) + "\n")
        print("\n".join(lines))
        sys.exit(0 if all(r["passed"] for r in res) else 1)
    elif a.cmd == "openapi":
        from agenthub.api import create_app
        out = Path(__file__).resolve().parent.parent / "openapi.json"
        out.write_text(json.dumps(create_app(s).openapi(), indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
