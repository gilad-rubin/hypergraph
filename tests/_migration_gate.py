"""A schema migration that only the event loop can let through."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from hypergraph.checkpointers import sqlite


class MigrationGate:
    """Holds ``ensure_schema`` until a coroutine calls ``release``.

    A migration running ON the loop can never be released, so it fails here
    instead of passing slowly.
    """

    def __init__(self, monkeypatch: Any) -> None:
        self.calls = 0
        self._running = threading.Event()
        self._released = threading.Event()
        self._migrate = sqlite.ensure_schema
        monkeypatch.setattr(sqlite, "ensure_schema", self._hold)

    def _hold(self, conn: Any) -> None:
        self.calls += 1
        self._running.set()
        if not self._released.wait(timeout=10):
            raise AssertionError("the event loop could not run while the schema was migrating")
        self._migrate(conn)

    async def reached(self) -> None:
        assert await asyncio.to_thread(self._running.wait, 10), "nothing migrated the schema"

    def release(self) -> None:
        self._released.set()
