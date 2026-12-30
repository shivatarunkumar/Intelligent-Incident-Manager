import type { AgentEvent } from "../../api/types";

// The agent's real workflow (Sherlock/incident_core/workflow.py), laid out as a U: investigate left→right, act right→left.
export interface FlowNode {
  id: string;
  label: string;
  detail: string;
  systems: string[];
  x: number;
  y: number;
}

export const NODES: FlowNode[] = [
  { id: "source", label: "Incident received", detail: "Pub/Sub error event", systems: ["Pub/Sub"], x: 100, y: 120 },
  { id: "intake", label: "Intake", detail: "Parse · dedupe · severity", systems: [], x: 320, y: 120 },
  { id: "audit_agent", label: "Audit agent", detail: "Job + validation records", systems: ["BigQuery"], x: 540, y: 50 },
  { id: "gcp_agent", label: "GCP agent", detail: "Logs, job state, files", systems: ["Airflow", "Dataflow", "Logging", "GCS"], x: 540, y: 190 },
  { id: "log_analyst", label: "Log analyst", detail: "Error digest · signatures", systems: [], x: 760, y: 120 },
  { id: "investigator", label: "Investigator", detail: "Root cause", systems: ["LLM"], x: 980, y: 120 },
  { id: "action_planner", label: "Action planner", detail: "Playbook → actions", systems: ["LLM"], x: 1200, y: 120 },
  { id: "code_reviewer", label: "Code reviewer", detail: "Only for code changes", systems: ["LLM"], x: 1200, y: 360 },
  { id: "action_reviewer", label: "Action reviewer", detail: "Safety policy + review", systems: [], x: 980, y: 360 },
  { id: "executor", label: "Executor", detail: "Safe retries only", systems: ["GCS"], x: 760, y: 360 },
  { id: "report_writer", label: "Report", detail: "Report + change request", systems: [], x: 540, y: 360 },
  { id: "record", label: "Recorded", detail: "Visible in IIM", systems: ["Postgres"], x: 320, y: 360 },
];

export interface FlowEdge {
  from: string;
  to: string;
  loop?: boolean; // investigator asking the gatherers for more evidence
}

export const EDGES: FlowEdge[] = [
  { from: "source", to: "intake" },
  { from: "intake", to: "audit_agent" },
  { from: "intake", to: "gcp_agent" },
  { from: "audit_agent", to: "log_analyst" },
  { from: "gcp_agent", to: "log_analyst" },
  { from: "log_analyst", to: "investigator" },
  { from: "investigator", to: "action_planner" },
  { from: "investigator", to: "audit_agent", loop: true },
  { from: "action_planner", to: "code_reviewer" },
  { from: "action_planner", to: "action_reviewer" },
  { from: "code_reviewer", to: "action_reviewer" },
  { from: "action_reviewer", to: "executor" },
  { from: "executor", to: "report_writer" },
  { from: "report_writer", to: "record" },
];

// Graph nodes that have no box of their own.
const ALIASES: Record<string, string> = { close_no_incident: "intake", code_writer: "action_planner" };

export type NodeStatus = "idle" | "active" | "done" | "error";

export interface NodeState {
  status: NodeStatus;
  duration: number | null;
  steps: number; // tool / LLM / decision events inside the node
  runs: number; // how many times the node ran (gatherers can run again)
  last: string | null;
  guarded: number; // entries withheld from the LLM, plus calls or answers stopped
}

export interface FlowState {
  nodes: Record<string, NodeState>;
  active: string | null;
  finished: boolean;
  failed: boolean;
  loops: number;
}

export function nodeId(raw: string | null): string | null {
  if (!raw) return null;
  const id = ALIASES[raw] ?? raw;
  return NODES.some((n) => n.id === id) ? id : null;
}

/** Replays the events of one investigation into the state of every box in the diagram. */
export function deriveFlow(events: AgentEvent[]): FlowState {
  const nodes: Record<string, NodeState> = {};
  for (const n of NODES) nodes[n.id] = { status: "idle", duration: null, steps: 0, runs: 0, last: null, guarded: 0 };
  let active: string | null = null;
  let loops = 0;
  if (events.length) nodes.source = { ...nodes.source, status: "done", last: "Error event picked up" };

  for (const e of events) {
    const id = nodeId(e.node);
    if (!id) continue;
    const n = nodes[id];
    if (e.kind === "start") {
      if (id === "audit_agent" && n.runs > 0) loops += 1;
      n.status = "active";
      n.runs += 1;
      active = id;
    } else if (e.kind === "end") {
      n.status = "done";
      n.duration = (n.duration ?? 0) + (e.duration_s ?? 0);
      n.last = (e.message ?? "").replace(/^■\s*/, "");
      if (active === id) active = null;
    } else if (e.kind === "error") {
      n.status = "error";
      n.last = (e.message ?? "").replace(/^✖\s*/, "");
      active = null;
    } else {
      n.steps += 1;
      if (e.kind === "guard") n.guarded += Number(e.data?.withheld) || 1;
      n.last = e.message;
    }
  }
  // Gatherers run in parallel: show whichever is still running.
  if (!active) active = NODES.find((n) => nodes[n.id].status === "active")?.id ?? null;
  const finished = nodes.record.status === "done";
  const failed = Object.values(nodes).some((n) => n.status === "error");
  return { nodes, active, finished, failed, loops };
}
