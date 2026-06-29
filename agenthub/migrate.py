from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agenthub.config import Settings

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def migrate(s: Settings) -> None:
    """Idempotent: roles, then each migrations/*.sql once (tracked in schema_migrations)."""
    with psycopg.connect(s.admin_database_url, autocommit=True) as conn:
        for role, pw in (("agenthub_app", s.app_password), ("agenthub_ro", s.ro_password)):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                conn.execute(
                    sql.SQL("CREATE ROLE {} LOGIN NOBYPASSRLS PASSWORD {}").format(
                        sql.Identifier(role), sql.Literal(pw)
                    )
                )
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY)")
        done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            with conn.transaction():
                conn.execute(f.read_text())  # type: ignore[arg-type]
                conn.execute("INSERT INTO schema_migrations VALUES (%s)", (f.name,))


def dsn_for(admin_dsn: str, user: str, password: str) -> str:
    return make_conninfo(admin_dsn, user=user, password=password)
