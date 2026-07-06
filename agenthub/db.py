from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

Row = dict[str, Any]


def J(value: Any) -> Jsonb:
    return Jsonb(value)


def one(cur: Any) -> Row:
    row = cur.fetchone()
    assert row is not None
    return row  # type: ignore[no-any-return]


class Db:
    def __init__(self, dsn: str, max_size: int = 10) -> None:
        self.pool: ConnectionPool[Connection[DictRow]] = ConnectionPool(
            dsn, min_size=1, max_size=max_size, kwargs={"row_factory": dict_row}, open=True
        )

    @contextmanager
    def tenant(self, tenant_id: Any) -> Iterator[Connection[DictRow]]:
        """One transaction scoped to a tenant; RLS filters every statement on it."""
        with self.pool.connection() as conn:
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
            yield conn

    @contextmanager
    def system(self) -> Iterator[Connection[DictRow]]:
        """No tenant set: RLS hides all tenant rows. Only SECURITY DEFINER functions see across."""
        with self.pool.connection() as conn:
            yield conn

    def close(self) -> None:
        self.pool.close()
