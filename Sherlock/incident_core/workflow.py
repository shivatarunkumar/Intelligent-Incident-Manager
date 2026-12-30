"""The incident workflow, a Google ADK `Workflow` (see df-agent.md §4 and §26).

intake ─┬─ (already handled) ─────────────────────────────────────────────────────────────▶ end
        ├─ (not an incident, e.g. job SUCCESS) → close_no_incident ───────────▶ report → record
        └─ [gatherers in parallel] → log_analyst → investigator ⇄ (more evidence, ≤ N rounds) → planner →
           (code_review) → action_review → executor → report → record

Every step runs inside a traced span (incident_core.trace): start, end, duration and a one-line outcome. The live monitor
draws the steps by name (iim-frontend/src/components/flow/model.ts), so renaming one means changing it there too.
"""

import logging
from datetime import datetime, timezone
from pathlib import Path

from google.adk import Workflow
from google.adk.workflow import JoinNode

from incident_core import adk, artifacts, guard
from incident_core.agents.gatherer import make_gatherer_step
from incident_core.agents.investigator import make_investigator_step, route_after_investigation
from incident_core.agents.log_analyst import make_log_analyst_step
from incident_core.agents.planner import make_planner_step, route_after_planning
from incident_core.agents.reviewers import make_action_review_step, make_code_review_step
from incident_core.knowledge import Knowledge
from incident_core.llm import llm_label
from incident_core.models import AUTO_APPROVED, NEEDS_HUMAN, REPORT
from incident_core.report.writer import SNAPSHOT_KEYS, incident_dir, write_report
from incident_core.trace import tracer

log = logging.getLogger(__name__)
ROLES = ("audit_agent", "gcp_agent", "investigator", "action_planner", "code_writer", "code_reviewer", "action_reviewer")  # LLM roles
NO_INCIDENT = "NO_INCIDENT"


def build_workflow(cfg: dict, pack, store) -> Workflow:
    guard.configure(cfg)
    knowledge = Knowledge(cfg["knowledge_dir"])
    gatherers = pack.gatherers()
    gatherer_names = [g.name for g in gatherers]

    def intake(state: dict) -> dict:
        incident_id, event = state["incident_id"], state["event"]
        tracer().event("intake", "note", f"event: {event.get('title')} (status {event.get('status')})")
        if not state.get("force") and store.is_handled(incident_id):
            tracer().event("intake", "decision", "already handled earlier - skipping (use agent-replay to force)")
            return {"duplicate": True, "status": "DUPLICATE"}
        incident_dir(cfg, incident_id)
        is_incident, reason = pack.incident_check(event)
        if not is_incident:
            tracer().event("intake", "decision", f"not an incident: {reason}")
            return {"duplicate": False, "severity": "NONE", "loops": 0, "no_incident_reason": reason}
        severity = pack.severity(event)
        tracer().event("intake", "decision", f"incident confirmed, severity {severity}; starting investigation")
        return {"duplicate": False, "severity": severity, "loops": 0}

    def route_intake(state: dict) -> str:
        if state.get("duplicate"):
            return "duplicate"
        return "no_incident" if state.get("no_incident_reason") else "investigate"

    def close_no_incident(state: dict) -> dict:
        reason = state["no_incident_reason"]
        return {
            "root_cause": {"category": NO_INCIDENT, "confidence": 1.0, "summary": reason, "method": "status_check",
                           "evidence_refs": [], "runbooks": [], "signature": None},  # fmt: skip
            "plan": [{"type": "REPORT_ONLY", "params": {}, "description": f"No action needed. {reason}", "steps": []}],
            "decisions": [{"action_type": "REPORT_ONLY", "decision": REPORT, "reasons": ["not an incident"]}],
            "executed": [],
            "status": NO_INCIDENT,
        }

    def executor(state: dict) -> dict:
        executed = []
        for action, decision in zip(state.get("plan", []), state.get("decisions", [])):
            if decision["decision"] != AUTO_APPROVED:
                continue
            record = {"action_type": action["type"], "params": action.get("params", {}), "actor": "df-agent",
                      "at": datetime.now(timezone.utc).isoformat()}  # fmt: skip
            try:
                record.update(status="DONE", result=pack.execute(action, state["incident_id"]))
                tracer().event("executor", "execution", f"{action['type']} DONE: {record['result']}", result=record["result"])
            except Exception as exc:
                record.update(status="FAILED", result={"error": str(exc)})
                tracer().event("executor", "execution", f"{action['type']} FAILED: {exc}", level=logging.ERROR)
            executed.append(record)
        if not executed:
            tracer().event("executor", "note", "nothing auto-approved; no actions executed")

        waiting = any(d["decision"] == NEEDS_HUMAN for d in state.get("decisions", []))
        manual = any(
            d["decision"] == REPORT and a["type"] != "REPORT_ONLY"
            for a, d in zip(state.get("plan", []), state.get("decisions", []))
        )
        failed = any(e["status"] != "DONE" for e in executed)
        status = "AWAITING_HUMAN" if (waiting or manual or failed or not executed) else "AUTO_RESOLVED"
        if not state.get("plan"):
            status = "AWAITING_HUMAN"
        return {"executed": executed, "status": status}

    def report(state: dict) -> dict:
        return {"report_paths": write_report(cfg, pack, state)}

    def record(state: dict) -> dict:
        executed = state.get("executed", [])
        rc = state.get("root_cause", {})
        store.record({
            "incident_id": state["incident_id"],
            "subject": state["event"].get("subject"),
            "event_status": state["event"].get("status"),
            "status": state["status"],
            "severity": state.get("severity"),
            "category": rc.get("category"),
            "confidence": rc.get("confidence"),
            "root_cause": rc.get("summary"),
            "actions": state.get("plan", []),
            "decisions": state.get("decisions", []),
            "executed_actions": executed,
            "executed_retry_count": sum(1 for e in executed if e["action_type"] == "RETRY_FILE" and e["status"] == "DONE"),
            "report_path": (state.get("report_paths") or {}).get("report_pdf"),
            "llm_models": {role: llm_label(cfg, role) for role in ROLES},
            "actor": "df-agent",
            "title": state["event"].get("title"),
            "artifacts_uri": artifacts.uri_for(cfg, state["incident_id"]),
            "snapshot": {k: state.get(k) for k in SNAPSHOT_KEYS},
        })  # fmt: skip
        tracer().event("record", "note", f"recorded status {state['status']} in the incident store")
        return {}

    step = adk.step
    intake_node = step("intake", intake, route=route_intake)
    closed = step("close_no_incident", close_no_incident)
    gather = tuple(step(g.name, make_gatherer_step(g, cfg), parallel=True) for g in gatherers)
    evidence_join = JoinNode(name="evidence_join")  # waits for all gatherers, in every round
    collect = adk.gather_step("collect_evidence", gatherer_names)
    log_analyst = step("log_analyst", make_log_analyst_step(cfg, knowledge, pack))
    investigator = step("investigator", make_investigator_step(cfg, knowledge), route=route_after_investigation)
    planner = step("action_planner", make_planner_step(cfg, knowledge, pack), route=route_after_planning)
    code_reviewer = step("code_reviewer", make_code_review_step(cfg, pack))
    action_reviewer = step("action_reviewer", make_action_review_step(cfg, knowledge, pack))
    execute = step("executor", executor)
    reporter = step("report_writer", report)
    recorder = step("record", record)

    return Workflow(
        name=adk.APP_NAME,
        edges=[
            ("START", intake_node),
            (intake_node, {"duplicate": skip_duplicate, "no_incident": closed, "investigate": gather}),
            (gather, evidence_join, collect, log_analyst, investigator),
            (investigator, {"more_evidence": gather, "plan": planner}),
            (planner, {"code_review": code_reviewer, "review": action_reviewer}),
            (code_reviewer, action_reviewer, execute, reporter, recorder),
            (closed, reporter),
        ],
    )


def skip_duplicate():
    """End of the run for an incident that was already handled."""


def run_workflow(cfg: dict, pack, store, state: dict, session_service=None, session_id: str = None) -> dict:
    """Runs one incident through the workflow. state: {incident_id, event, force}. Returns the final state."""
    return adk.run(build_workflow(cfg, pack, store), state, session_service, session_id)


def sqlite_sessions(cfg: dict):
    """ADK sessions on disk (.state/sessions.sqlite): every step's output and state changes, one session per run."""
    from google.adk.sessions.sqlite_session_service import SqliteSessionService

    path = Path(cfg["state_dir"]) / "sessions.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteSessionService(str(path))


def to_mermaid(workflow: Workflow) -> str:
    """The workflow as a Mermaid diagram, from its real nodes and edges. Dashed arrows are conditional."""
    ids = {"__START__": "start_node"}  # `start`/`end` are reserved words in Mermaid
    lines = ["graph TD;"]
    for n in workflow.graph.nodes:
        node_id = ids.setdefault(n.name, n.name)
        lines.append(f"\t{node_id}([start])" if node_id == "start_node" else f"\t{node_id}({n.name})")
    for e in workflow.graph.edges:
        arrow = f"-. {e.route} .->" if e.route is not None else "-->"
        lines.append(f"\t{ids[e.from_node.name]} {arrow} {ids[e.to_node.name]};")
    return "\n".join(lines) + "\n"
