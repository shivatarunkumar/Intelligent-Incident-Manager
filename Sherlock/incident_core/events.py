"""Live monitor feed (project.md §7a): trace steps → agent_events, agent state + heartbeat → agent_status.

Everything is written by one background thread from a queue, best effort: a slow or unreachable database never
delays or fails an investigation (events are dropped with one warning instead).
"""

import logging
import os
import queue
import socket
import threading
from datetime import datetime, timezone

from incident_core.db import jsonb

log = logging.getLogger(__name__)

IDLE, INVESTIGATING, STOPPED = "IDLE", "INVESTIGATING", "STOPPED"
HEARTBEAT_S = 30
_MAX_QUEUE = 5000


def _pg_text(value):
    return value.replace("\x00", "") if value else value  # Postgres text cannot hold NUL


class LiveEvents:
    def __init__(self, db, app_id: str):
        self.db = db
        self.app_id = app_id
        self.state, self.incident_id = IDLE, None
        self.started_at = datetime.now(timezone.utc)
        self._queue: queue.Queue = queue.Queue(maxsize=_MAX_QUEUE)
        self._stop = threading.Event()
        self._warned = False
        self._writer = threading.Thread(target=self._write_loop, name="live-events", daemon=True)
        self._beat = threading.Thread(target=self._heartbeat_loop, name="live-heartbeat", daemon=True)

    # --- public -------------------------------------------------------------------------------------
    def start(self, prune_days: int = 30) -> "LiveEvents":
        self._writer.start()
        self._beat.start()
        self._put(("prune", prune_days))
        self.status(IDLE)
        return self

    def emit(self, incident_id: str, record: dict) -> None:
        """Called by the tracer for every step (any thread)."""
        self._put(("event", incident_id, record))

    def llm_call(self, incident_id: str, record: dict) -> None:
        """Audit record of one model call (incident_core/guard.py)."""
        self._put(("llm_call", incident_id, record))

    def status(self, state: str, incident_id: str = None) -> None:
        self.state, self.incident_id = state, incident_id
        self._put(("status",))

    def stop(self, timeout: float = 5.0) -> None:
        self.status(STOPPED)
        self._stop.set()
        self._put(("stop",))
        self._writer.join(timeout)

    # --- internals ----------------------------------------------------------------------------------
    def _put(self, item) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self._warn("live event queue full; dropping events")

    def _warn(self, message: str) -> None:
        if not self._warned:
            log.warning("live monitor: %s (further problems are not logged)", message)
            self._warned = True

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            self._put(("status",))

    def _write_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item[0] == "stop":
                return
            try:
                if item[0] == "event":
                    self._insert_event(item[1], item[2])
                elif item[0] == "llm_call":
                    self._insert_llm_call(item[1], item[2])
                elif item[0] == "status":
                    self._write_status()
                elif item[0] == "prune":
                    self.db.execute("DELETE FROM agent_events WHERE ts < now() - make_interval(days => %s)", (item[1],))
            except Exception as exc:  # noqa: BLE001 - best effort by design
                self._warn(f"database write failed: {exc}")

    def _insert_event(self, incident_id: str, r: dict) -> None:
        self.db.execute(
            "INSERT INTO agent_events (app_id, incident_id, ts, elapsed_s, node, kind, message, duration_s, data) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (self.app_id, incident_id, r["ts"], r.get("elapsed_s"), r.get("node"), r.get("kind"), r.get("message"),
             r.get("duration_s"), jsonb(r.get("data"))),
        )  # fmt: skip

    def _insert_llm_call(self, incident_id: str, r: dict) -> None:
        self.db.execute(
            """INSERT INTO llm_calls (app_id, incident_id, ts, role, purpose, model, hosted, verdict, reason, findings, withheld,
                                      prompt_chars, prompt_sha256, prompt, response, duration_s)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (self.app_id, incident_id, r["ts"], r["role"], r["purpose"], r["model"], r["hosted"], r["verdict"], r["reason"],
             jsonb(r["findings"]), r["withheld"], r.get("prompt_chars"), r.get("prompt_sha256"), _pg_text(r["prompt"]),
             _pg_text(r["response"]), r["duration_s"]),
        )  # fmt: skip

    def _write_status(self) -> None:
        self.db.execute(
            """INSERT INTO agent_status (app_id, state, incident_id, host, pid, started_at, heartbeat_at)
               VALUES (%s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (app_id) DO UPDATE SET state = EXCLUDED.state, incident_id = EXCLUDED.incident_id,
                   host = EXCLUDED.host, pid = EXCLUDED.pid, started_at = EXCLUDED.started_at, heartbeat_at = now()""",
            (self.app_id, self.state, self.incident_id, socket.gethostname(), os.getpid(), self.started_at),
        )
