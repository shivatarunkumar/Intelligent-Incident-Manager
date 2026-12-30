"""HTTP API (project.md §6). No authentication: local use only."""

import asyncio
import json

from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app import artifacts, db
from app.approvals import run_approval
from app.config import get_settings
from app.live import STATUS_SQL, hub
from app.timeline import build_timeline

router = APIRouter(prefix="/api")

PENDING_SQL = "a.state = 'PENDING' AND a.decision = 'NEEDS_HUMAN'"

APPS_SQL = f"""
SELECT ap.app_id, ap.name, ap.description, ap.created_at, ap.last_seen_at,
       s.state AS agent_state, s.incident_id AS agent_incident_id, s.heartbeat_at, s.host AS agent_host,
       COALESCE(s.state <> 'STOPPED' AND s.heartbeat_at > now() - interval '2 minutes', false) AS agent_online,
       COUNT(i.incident_id) AS total,
       COUNT(i.incident_id) FILTER (WHERE i.status = 'AWAITING_HUMAN') AS awaiting_human,
       COUNT(i.incident_id) FILTER (WHERE i.status IN ('AUTO_RESOLVED', 'APPROVED_BY_HUMAN')) AS resolved,
       COUNT(i.incident_id) FILTER (WHERE i.status = 'ERROR') AS errors,
       MAX(i.updated_at) AS last_incident_at,
       (SELECT COUNT(*) FROM actions a JOIN incidents i2 USING (incident_id)
         WHERE i2.app_id = ap.app_id AND {PENDING_SQL}) AS pending_approvals
FROM applications ap
LEFT JOIN agent_status s ON s.app_id = ap.app_id
LEFT JOIN incidents i ON i.app_id = ap.app_id
{{where}}
GROUP BY ap.app_id, s.app_id
ORDER BY ap.name
"""


class Decision(BaseModel):
    actor: str = Field(min_length=1, max_length=100, description="who decides (typed name; no login yet)")
    comment: str | None = Field(default=None, max_length=2000)


class ProposalDecision(Decision):
    decision: Literal["accept", "reject"]


@router.get("/health")
async def health():
    row = await db.fetch_one("SELECT now() AS db_time")
    return {"ok": True, "db_time": row["db_time"]}


@router.get("/applications")
async def list_applications():
    return await db.fetch_all(APPS_SQL.format(where=""))


@router.get("/applications/{app_id}")
async def get_application(app_id: str):
    rows = await db.fetch_all(APPS_SQL.format(where="WHERE ap.app_id = %s"), (app_id,))
    if not rows:
        raise HTTPException(404, f"unknown application {app_id}")
    return rows[0]


@router.get("/applications/{app_id}/status")
async def get_status(app_id: str):
    return await db.fetch_one(STATUS_SQL, (app_id,)) or {"app_id": app_id, "state": "UNKNOWN", "online": False}


@router.get("/applications/{app_id}/incidents")
async def list_incidents(app_id: str, status: str | None = None, category: str | None = None,
                         q: str | None = None, awaiting: bool = False,
                         limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    where, params = ["i.app_id = %s"], [app_id]
    if status:
        where.append("i.status = %s")
        params.append(status)
    if category:
        where.append("i.category = %s")
        params.append(category)
    if q:
        where.append("(i.incident_id ILIKE %s OR i.subject ILIKE %s OR i.title ILIKE %s OR i.root_cause ILIKE %s)")
        params += [f"%{q}%"] * 4
    if awaiting:
        where.append(f"EXISTS (SELECT 1 FROM actions a WHERE a.incident_id = i.incident_id AND {PENDING_SQL})")
    clause = " AND ".join(where)
    total = await db.fetch_one(f"SELECT COUNT(*) AS n FROM incidents i WHERE {clause}", params)
    rows = await db.fetch_all(
        f"""SELECT i.incident_id, i.subject, i.title, i.event_status, i.status, i.severity, i.category, i.confidence,
                   i.root_cause, i.created_at, i.updated_at,
                   (SELECT COUNT(*) FROM actions a WHERE a.incident_id = i.incident_id AND {PENDING_SQL})
                       AS pending_approvals
            FROM incidents i WHERE {clause} ORDER BY i.updated_at DESC LIMIT %s OFFSET %s""",
        [*params, limit, offset],
    )  # fmt: skip
    return {"total": total["n"], "items": rows}


async def _incident(incident_id: str) -> dict:
    row = await db.fetch_one(
        "SELECT i.*, ap.name AS app_name FROM incidents i JOIN applications ap USING (app_id) WHERE i.incident_id = %s",
        (incident_id,),
    )
    if not row:
        raise HTTPException(404, f"unknown incident {incident_id}")
    return row


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: str):
    incident = await _incident(incident_id)
    incident["actions"] = await db.fetch_all("SELECT * FROM actions WHERE incident_id = %s ORDER BY seq", (incident_id,))
    incident["approvals"] = await db.fetch_all(
        "SELECT * FROM approvals WHERE incident_id = %s ORDER BY created_at DESC", (incident_id,))
    incident["runs"] = await db.fetch_all(
        """SELECT id, status, category, confidence, executed_actions, executed_retry_count, actor, created_at
           FROM incident_runs WHERE incident_id = %s ORDER BY created_at DESC""", (incident_id,))
    intake = await db.fetch_all(
        """SELECT ts, kind, message FROM agent_events
           WHERE incident_id = %s AND node = 'intake' AND kind IN ('start', 'decision') ORDER BY id""", (incident_id,))
    incident["timeline"] = build_timeline(incident, incident["runs"], incident["approvals"], intake)
    return incident


@router.get("/incidents/{incident_id}/events")
async def incident_events(incident_id: str, after_id: int = 0):
    return await db.fetch_all("SELECT * FROM agent_events WHERE incident_id = %s AND id > %s ORDER BY id",
                              (incident_id, after_id))  # fmt: skip


@router.get("/incidents/{incident_id}/llm-calls")
async def incident_llm_calls(incident_id: str):
    """Audit of the incident's LLM calls: what was sent, what was withheld, what was blocked (project.md §7c)."""
    return await db.fetch_all("SELECT * FROM llm_calls WHERE incident_id = %s ORDER BY id", (incident_id,))


@router.get("/applications/{app_id}/runs")
async def recent_runs(app_id: str, limit: int = Query(10, ge=1, le=100)):
    """Latest investigations of an application with their outcome (for the live monitor)."""
    return await db.fetch_all(
        """SELECT * FROM (
             SELECT DISTINCT ON (r.incident_id) r.incident_id, r.status, r.category, r.confidence, r.created_at,
                    i.subject, i.title
             FROM incident_runs r LEFT JOIN incidents i USING (incident_id)
             WHERE r.app_id = %s AND r.actor = 'df-agent'
             ORDER BY r.incident_id, r.created_at DESC) latest
           ORDER BY created_at DESC LIMIT %s""",
        (app_id, limit),
    )


@router.get("/incidents/{incident_id}/files/{name}")
async def incident_file(incident_id: str, name: str):
    if name not in artifacts.FILES:
        raise HTTPException(404, f"unknown file {name}; one of {sorted(artifacts.FILES)}")
    incident = await _incident(incident_id)
    data = await artifacts.read(incident.get("artifacts_uri"), name)
    if data is None:
        raise HTTPException(404, f"{name} not found for incident {incident_id}")
    headers = {"Content-Disposition": f'inline; filename="{incident_id[:8]}-{name}"'}
    return Response(content=data, media_type=artifacts.media_type(name), headers=headers)


async def _decide(incident_id: str, action_id: int, decision: str, body: Decision):
    action = await db.fetch_one("SELECT * FROM actions WHERE id = %s AND incident_id = %s", (action_id, incident_id))
    if not action:
        raise HTTPException(404, f"action {action_id} not found on incident {incident_id}")
    if action["state"] != "PENDING" or action["decision"] != "NEEDS_HUMAN":
        raise HTTPException(409, f"action {action_id} is not awaiting approval (state {action['state']})")
    code, result = await run_approval(get_settings(), incident_id, action_id, decision, body.actor.strip(), body.comment)
    if code in (2, 3):
        raise HTTPException(409, result.get("error", "not awaiting approval"))
    if code != 0:
        raise HTTPException(502, result.get("error", "approval failed"))
    return result


@router.post("/incidents/{incident_id}/actions/{action_id}/approve")
async def approve(incident_id: str, action_id: int, body: Decision):
    return await _decide(incident_id, action_id, "approve", body)


@router.post("/incidents/{incident_id}/actions/{action_id}/reject")
async def reject(incident_id: str, action_id: int, body: Decision):
    return await _decide(incident_id, action_id, "reject", body)


@router.post("/incidents/{incident_id}/actions/{action_id}/proposal")
async def decide_proposal(incident_id: str, action_id: int, body: ProposalDecision):
    """Accept or reject a proposed change (e.g. a code change). Only recorded: nothing is executed; the person
    applies an accepted code change and raises the PR themselves."""
    action = await db.fetch_one("SELECT * FROM actions WHERE id = %s AND incident_id = %s", (action_id, incident_id))
    if not action:
        raise HTTPException(404, f"action {action_id} not found on incident {incident_id}")
    if not action["type"].startswith("PROPOSE_"):
        raise HTTPException(409, f"{action['type']} is not a proposal")
    if action["state"] in ("ACCEPTED", "REJECTED_BY_HUMAN"):
        raise HTTPException(409, f"this proposal was already {action['state'].lower().replace('_', ' ')}")
    accepted = body.decision == "accept"
    note = {"note": "recorded only; the change is applied by a person (e.g. git apply + pull request)"}
    await db.run_in_transaction([
        ("""INSERT INTO approvals (incident_id, action_id, action_type, decision, actor, comment, status, result)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
         (incident_id, action_id, action["type"], "APPROVE" if accepted else "REJECT", body.actor.strip(),
          body.comment, "ACCEPTED" if accepted else "REJECTED", json.dumps(note))),
        ("UPDATE actions SET state = %s, updated_at = now() WHERE id = %s",
         ("ACCEPTED" if accepted else "REJECTED_BY_HUMAN", action_id)),
        ("UPDATE incidents SET updated_at = now() WHERE incident_id = %s", (incident_id,)),
    ])  # fmt: skip
    return {"incident_id": incident_id, "action_id": action_id, "state": "ACCEPTED" if accepted else "REJECTED_BY_HUMAN"}


@router.get("/applications/{app_id}/live")
async def live(app_id: str, request: Request):
    """Server-Sent Events: `agent_status` and `agent_event` messages for this application."""
    q = hub.subscribe()

    async def stream():
        try:
            yield "retry: 3000\n\n"
            while True:
                if await request.is_disconnected():
                    return
                try:
                    kind, app, data = await asyncio.wait_for(q.get(), timeout=15)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if app == app_id:
                    yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"
        finally:
            hub.unsubscribe(q)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})  # fmt: skip
