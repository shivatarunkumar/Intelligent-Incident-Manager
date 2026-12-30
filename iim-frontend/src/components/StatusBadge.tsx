import { human } from "../util/format";

const TONE: Record<string, string> = {
  AUTO_RESOLVED: "ok",
  APPROVED_BY_HUMAN: "ok",
  EXECUTED: "ok",
  ACCEPTED: "ok",
  APPROVE: "ok",
  REQUEST_CHANGES: "bad",
  INSUFFICIENT: "warn",
  DONE: "ok",
  AWAITING_HUMAN: "warn",
  PENDING: "warn",
  NEEDS_HUMAN: "warn",
  ERROR: "bad",
  FAILED: "bad",
  BLOCKED: "bad",
  REJECTED: "bad",
  REJECTED_BY_HUMAN: "muted",
  NO_INCIDENT: "muted",
  DUPLICATE: "muted",
  INFO: "muted",
  REPORT: "muted",
  INVESTIGATING: "accent",
  ALLOWED: "ok",
  WITHHELD: "accent",
  OUTPUT_REJECTED: "bad",
  IDLE: "ok",
  STOPPED: "muted",
};

const LABEL: Record<string, string> = {
  AWAITING_HUMAN: "Needs attention",
  APPROVED_BY_HUMAN: "Approved",
  REJECTED_BY_HUMAN: "Rejected",
  AUTO_RESOLVED: "Auto-resolved",
  NEEDS_HUMAN: "Needs approval",
  PENDING: "Awaiting approval",
  INFO: "Manual step",
  ACCEPTED: "Accepted",
  ALLOWED: "Nothing sensitive found",
  WITHHELD: "Sensitive entries withheld",
  OUTPUT_REJECTED: "Answer rejected",
  APPROVE: "Review: approve",
  REQUEST_CHANGES: "Review: changes requested",
  INSUFFICIENT: "Review: insufficient",
};

export function StatusBadge({ value, label }: { value: string | null | undefined; label?: string }) {
  if (!value) return <span className="badge muted">—</span>;
  return <span className={`badge ${TONE[value] ?? "muted"}`}>{label ?? LABEL[value] ?? human(value)}</span>;
}

export function AgentBadge({ state, online }: { state: string | null | undefined; online: boolean }) {
  if (!online || !state) return <span className="badge muted"><span className="dot" /> Agent offline</span>;
  if (state === "INVESTIGATING")
    return <span className="badge accent"><span className="dot pulse" /> Investigating</span>;
  return <span className="badge ok"><span className="dot" /> Agent online</span>;
}
