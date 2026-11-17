"""Live monitor hub: one LISTEN connection on channel iim_live, fanned out to every open browser stream (SSE).

The agent inserts agent_events / updates agent_status; triggers NOTIFY with the row id; the hub reads the row and
broadcasts it. If the connection drops, the hub reconnects every few seconds (browsers keep their stream open).
"""

import asyncio
import json
import logging

import psycopg
from psycopg.rows import dict_row

from app import db

log = logging.getLogger(__name__)

EVENT_SQL = "SELECT * FROM agent_events WHERE id = %s"
STATUS_SQL = """SELECT s.*, (s.state <> 'STOPPED' AND s.heartbeat_at > now() - interval '2 minutes') AS online
                FROM agent_status s WHERE s.app_id = %s"""


class LiveHub:
    def __init__(self):
        self._subscribers: set[asyncio.Queue] = set()
        self._task: asyncio.Task | None = None

    def start(self, url: str) -> None:
        self._task = asyncio.create_task(self._run(url))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, kind: str, app_id: str, data: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait((kind, app_id, data))
            except asyncio.QueueFull:  # a stalled browser misses events rather than blocking everyone
                pass

    async def _run(self, url: str) -> None:
        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(url, autocommit=True, row_factory=dict_row,
                                                             prepare_threshold=None)
                async with conn:
                    await conn.execute("LISTEN iim_live")
                    log.info("live hub listening")
                    async for note in conn.notifies():
                        await self._handle(json.loads(note.payload))
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001 - keep the hub alive
                log.warning("live hub: %s; reconnecting in 3s", exc)
                await asyncio.sleep(3)

    async def _handle(self, note: dict) -> None:
        if note.get("type") == "event":
            row = await db.fetch_one(EVENT_SQL, (note["id"],))
            if row:
                self._broadcast("agent_event", row["app_id"], row)
        elif note.get("type") == "status":
            row = await db.fetch_one(STATUS_SQL, (note["app_id"],))
            if row:
                self._broadcast("agent_status", row["app_id"], row)


hub = LiveHub()
