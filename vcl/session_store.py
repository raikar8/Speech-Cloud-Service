"""Dialog context per session, kept outside the gateway pod.

Because context lives in Redis (Azure Managed Redis in the cloud), a car
whose WebSocket drops can reconnect to ANY gateway pod and say "a bit
warmer" and still be understood. Gateway pods stay disposable.

Context is a nice-to-have: if Redis is slow or down, the turn continues
without it. It never fails a turn.
"""
from __future__ import annotations

import logging
import os

from .telemetry import log_event

TTL_S = int(os.getenv("SESSION_TTL_S", "1800"))
log = logging.getLogger("session_store")


class SessionStore:
    def __init__(self, url: str | None):
        self._mem: dict[str, dict] = {}
        self._redis = None
        if url:
            import redis.asyncio as redis
            self._redis = redis.from_url(url, decode_responses=True,
                                         socket_timeout=0.2, socket_connect_timeout=0.5)

    @property
    def backend(self) -> str:
        return "redis" if self._redis else "memory"

    async def get(self, session_id: str) -> dict:
        if not self._redis:
            return dict(self._mem.get(session_id, {}))
        try:
            return await self._redis.hgetall(f"sess:{session_id}")
        except Exception as exc:
            log_event(log, "session_store.degraded", op="get", error=type(exc).__name__)
            return {}

    async def update(self, session_id: str, **fields) -> None:
        fields = {k: str(v) for k, v in fields.items() if v is not None}
        if not fields:
            return
        if not self._redis:
            self._mem.setdefault(session_id, {}).update(fields)
            return
        try:
            key = f"sess:{session_id}"
            async with self._redis.pipeline(transaction=False) as p:
                p.hset(key, mapping=fields)
                p.expire(key, TTL_S)
                await p.execute()
        except Exception as exc:
            log_event(log, "session_store.degraded", op="update", error=type(exc).__name__)

    async def features(self, vehicle: str) -> dict:
        """Online features for one vehicle (workbook 7c), written by mlops/features.py.

        Same degrade rule as context: missing or slow features never fail a turn.
        """
        if not self._redis:
            return {}
        try:
            return await self._redis.hgetall(f"features:{vehicle}")
        except Exception as exc:
            log_event(log, "session_store.degraded", op="features", error=type(exc).__name__)
            return {}
