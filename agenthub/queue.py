"""Redis is only a wake-up hint. Losing it costs latency (poll interval), never correctness."""
import contextlib
from typing import Any

import redis

KEY = "agenthub:wake"


def client(url: str | None) -> Any:
    return redis.Redis.from_url(url, socket_timeout=2) if url else None


def notify(r: Any) -> None:
    if r is not None:
        with contextlib.suppress(redis.RedisError):
            r.lpush(KEY, "1")
            r.ltrim(KEY, 0, 99)


def wait(r: Any, seconds: float) -> None:
    import time

    if r is not None:
        try:
            r.brpop([KEY], timeout=max(1, int(seconds)))
            return
        except redis.RedisError:
            pass
    time.sleep(seconds)
