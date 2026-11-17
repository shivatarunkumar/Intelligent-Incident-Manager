"""Incident records: the IIM Postgres database (UI index, agent memory, audit trail), mirrored to a local JSONL file.

Postgres replaced BigQuery file_audit.agent_incidents on 2026-11-17 (project.md §5). Without DATABASE_URL, or while
the database is unreachable, the local mirror keeps the agent working (duplicate check + retry counting).
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from incident_core.db import jsonb
from incident_core.models import AUTO_APPROVED, NEEDS_HUMAN, REJECTED

log = logging.getLogger(__name__)

HANDLED_STATUSES = ("AUTO_RESOLVED", "AWAITING_HUMAN", "APPROVED_BY_HUMAN", "REJECTED_BY_HUMAN", "NO_INCIDENT",
                    "DUPLICATE")  # fmt: skip

# State of a planned action in the database (actions.state).
PENDING, EXECUTED, FAILED, REJECTED_BY_HUMAN, BLOCKED, INFO = (
    "PENDING", "EXECUTED", "FAILED", "REJECTED_BY_HUMAN", "BLOCKED", "INFO")  # fmt: skip


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def action_states(plan: list, decisions: list, executed: list) -> list:
    """[(state, result)] per planned action, from the policy decision and what the executor did."""
    remaining = list(executed or [])
    out = []
    for action, decision in zip(plan or [], decisions or []):
        verdict = decision.get("decision")
        if verdict == AUTO_APPROVED:
            match = next((e for e in remaining if e.get("action_type") == action.get("type")), None)
            if match is None:
                out.append((INFO, None))
                continue
            remaining.remove(match)
            out.append((EXECUTED if match.get("status") == "DONE" else FAILED, match.get("result")))
        elif verdict == NEEDS_HUMAN:
            out.append((PENDING, None))
        elif verdict == REJECTED:
            out.append((BLOCKED, {"reasons": decision.get("reasons")}))
        else:  # REPORT: a manual step for a person, never executed by the agent
            out.append((INFO, None))
    return out


class LocalIncidentStore:
    def __init__(self, state_dir: str):
        self.path = Path(state_dir) / "incidents.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _rows(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]

    def record(self, row: dict):
        with self.path.open("a") as f:
            f.write(json.dumps(row, default=str) + "\n")

    def is_handled(self, incident_id: str) -> bool:
        return any(r["incident_id"] == incident_id and r.get("status") in HANDLED_STATUSES for r in self._rows())

    def history(self, subject: str, limit: int = 20) -> list:
        keys = ("incident_id", "status", "category", "executed_retry_count", "actor", "created_at")
        rows = [r for r in self._rows() if r.get("subject") == subject]
        return [{k: r.get(k) for k in keys} for r in reversed(rows)][:limit]

    def retries_24h(self, subject: str) -> int:
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        return sum(
            int(r.get("executed_retry_count") or 0)
            for r in self._rows()
            if r.get("subject") == subject and datetime.fromisoformat(r["created_at"]) >= since
        )


class PostgresIncidentStore:
    """incident_runs is append-only; incidents and actions hold the current state the UI shows."""

    def __init__(self, db, app_id: str, app_name: str):
        self.db = db
        self.app_id = app_id
        self.app_name = app_name

    def register(self) -> None:
        """Creates or refreshes this agent's application row (it shows up on the IIM dashboard)."""
        self.db.execute(
            "INSERT INTO applications (app_id, name, last_seen_at) VALUES (%s, %s, now()) "
            "ON CONFLICT (app_id) DO UPDATE SET name = EXCLUDED.name, last_seen_at = now()",
            (self.app_id, self.app_name),
        )

    def record(self, row: dict) -> None:
        snapshot = row.get("snapshot")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO applications (app_id, name, last_seen_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (app_id) DO UPDATE SET last_seen_at = now()",
                (self.app_id, self.app_name),
            )
            conn.execute(
                """INSERT INTO incident_runs (incident_id, app_id, subject, event_status, status, severity, category,
                       confidence, root_cause, actions, decisions, executed_actions, executed_retry_count, report_path,
                       llm_models, actor)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (row["incident_id"], self.app_id, row.get("subject"), row.get("event_status"), row["status"],
                 row.get("severity"), row.get("category"), row.get("confidence"), row.get("root_cause"),
                 jsonb(row.get("actions")), jsonb(row.get("decisions")), jsonb(row.get("executed_actions")),
                 int(row.get("executed_retry_count") or 0), row.get("report_path"), jsonb(row.get("llm_models")),
                 row.get("actor")),
            )  # fmt: skip
            # A run without a snapshot (an error or an approval) only changes the status; it keeps everything else.
            conn.execute(
                """INSERT INTO incidents (incident_id, app_id, subject, title, event_status, status, severity, category,
                       confidence, root_cause, artifacts_uri, snapshot)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (incident_id) DO UPDATE SET
                       status = EXCLUDED.status, updated_at = now(),
                       subject = COALESCE(EXCLUDED.subject, incidents.subject),
                       title = COALESCE(EXCLUDED.title, incidents.title),
                       event_status = COALESCE(EXCLUDED.event_status, incidents.event_status),
                       severity = COALESCE(EXCLUDED.severity, incidents.severity),
                       category = COALESCE(EXCLUDED.category, incidents.category),
                       confidence = COALESCE(EXCLUDED.confidence, incidents.confidence),
                       root_cause = COALESCE(EXCLUDED.root_cause, incidents.root_cause),
                       artifacts_uri = COALESCE(EXCLUDED.artifacts_uri, incidents.artifacts_uri),
                       snapshot = COALESCE(EXCLUDED.snapshot, incidents.snapshot)""",
                (row["incident_id"], self.app_id, row.get("subject"), row.get("title"), row.get("event_status"),
                 row["status"], row.get("severity"), row.get("category"), row.get("confidence"), row.get("root_cause"),
                 row.get("artifacts_uri"), jsonb(snapshot)),
            )  # fmt: skip
            if snapshot is not None:  # a new investigation replaces the plan
                conn.execute("DELETE FROM actions WHERE incident_id = %s", (row["incident_id"],))
                plan, decisions = snapshot.get("plan") or [], snapshot.get("decisions") or []
                states = action_states(plan, decisions, snapshot.get("executed"))
                reviews = {r.get("action_type"): r for r in (snapshot.get("code_review") or {}).get("reviews", [])}
                for seq, (action, decision, (state, result)) in enumerate(zip(plan, decisions, states)):
                    review = reviews.get(action.get("type")) if action.get("type") == "PROPOSE_CODE_CHANGE" else None
                    conn.execute(
                        """INSERT INTO actions (incident_id, seq, type, params, description, steps, decision, reasons,
                               state, result, patch, patch_explanation, patch_files, patch_problems, review)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (row["incident_id"], seq, action.get("type"), jsonb(action.get("params")),
                         action.get("description"), jsonb(action.get("steps")), decision.get("decision"),
                         jsonb(decision.get("reasons")), state, jsonb(result), action.get("patch"),
                         action.get("patch_explanation"), jsonb(action.get("patch_files")),
                         jsonb(action.get("patch_problems")), jsonb(review)),
                    )  # fmt: skip

    def is_handled(self, incident_id: str) -> bool:
        row = self.db.one(
            "SELECT 1 AS hit FROM incident_runs WHERE app_id = %s AND incident_id = %s AND status = ANY(%s) LIMIT 1",
            (self.app_id, incident_id, list(HANDLED_STATUSES)),
        )
        return row is not None

    def retries_24h(self, subject: str) -> int:
        row = self.db.one(
            "SELECT COALESCE(SUM(executed_retry_count), 0) AS n FROM incident_runs "
            "WHERE app_id = %s AND subject = %s AND created_at >= now() - interval '24 hours'",
            (self.app_id, subject),
        )
        return int(row["n"]) if row else 0

    def history(self, subject: str, limit: int = 20) -> list:
        """This application's earlier runs for the same subject (file), newest first."""
        return self.db.all(
            "SELECT incident_id, status, category, executed_retry_count, actor, created_at FROM incident_runs "
            "WHERE app_id = %s AND subject = %s ORDER BY created_at DESC LIMIT %s",
            (self.app_id, subject, limit),
        )

    # --- approvals ------------------------------------------------------------------------------------
    def get_incident(self, incident_id: str):
        return self.db.one("SELECT * FROM incidents WHERE incident_id = %s AND app_id = %s", (incident_id, self.app_id))

    def pending_actions(self, incident_id: str) -> list:
        return self.db.all(
            "SELECT * FROM actions WHERE incident_id = %s AND state = %s AND decision = %s ORDER BY seq",
            (incident_id, PENDING, NEEDS_HUMAN),
        )

    def resolve_action(self, action_id: int, state: str, result) -> None:
        self.db.execute("UPDATE actions SET state = %s, result = %s, updated_at = now() WHERE id = %s",
                        (state, jsonb(result), action_id))  # fmt: skip

    def add_approval(self, incident_id: str, action_id, action_type: str, decision: str, actor: str, comment: str,
                     status: str, result) -> None:
        self.db.execute(
            "INSERT INTO approvals (incident_id, action_id, action_type, decision, actor, comment, status, result) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (incident_id, action_id, action_type, decision, actor, comment or None, status, jsonb(result)),
        )


class CompositeStore:
    """Writes to every store; reads from the primary (Postgres) and falls back to the local mirror if it errors."""

    def __init__(self, primary, local: LocalIncidentStore):
        self.primary = primary
        self.local = local

    def record(self, row: dict):
        row = {"created_at": now_iso(), **row}
        self.local.record({k: v for k, v in row.items() if k != "snapshot"})  # the mirror stays small
        if self.primary is not None:
            try:
                self.primary.record(row)
            except Exception as exc:
                log.error("could not record incident in the IIM database (kept locally): %s", exc)

    def _read(self, method: str, *args):
        if self.primary is not None:
            try:
                return getattr(self.primary, method)(*args)
            except Exception as exc:
                log.warning("database read %s failed, using local log: %s", method, exc)
        return getattr(self.local, method)(*args)

    def is_handled(self, incident_id: str) -> bool:
        return self._read("is_handled", incident_id)

    def retries_24h(self, subject: str) -> int:
        return self._read("retries_24h", subject)

    def history(self, subject: str) -> list:
        return self._read("history", subject)
