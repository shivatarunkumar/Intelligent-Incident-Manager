// Shapes returned by the IIM API (backend/app/routes.py).

export interface Application {
  app_id: string;
  name: string;
  description: string | null;
  last_seen_at: string | null;
  agent_state: AgentState | null;
  agent_incident_id: string | null;
  agent_host: string | null;
  heartbeat_at: string | null;
  agent_online: boolean;
  total: number;
  awaiting_human: number;
  resolved: number;
  errors: number;
  pending_approvals: number;
  last_incident_at: string | null;
}

export type AgentState = "IDLE" | "INVESTIGATING" | "STOPPED" | "UNKNOWN";

export interface AgentStatus {
  app_id: string;
  state: AgentState;
  incident_id: string | null;
  host?: string | null;
  heartbeat_at?: string | null;
  started_at?: string | null;
  online: boolean;
}

export interface IncidentSummary {
  incident_id: string;
  subject: string | null;
  title: string | null;
  event_status: string | null;
  status: string;
  severity: string | null;
  category: string | null;
  confidence: number | null;
  root_cause: string | null;
  created_at: string;
  updated_at: string;
  pending_approvals: number;
}

export interface Action {
  id: number;
  seq: number;
  type: string;
  params: Record<string, unknown> | null;
  description: string | null;
  steps: string[] | null;
  decision: string | null;
  reasons: string[] | null;
  state: "PENDING" | "EXECUTED" | "FAILED" | "REJECTED_BY_HUMAN" | "BLOCKED" | "INFO" | "ACCEPTED";
  result: unknown;
  updated_at: string;
  // Code-change proposal (PROPOSE_CODE_CHANGE): the recommended edit, never applied by the agent.
  patch: string | null;
  patch_explanation: string | null;
  patch_files: string[] | null;
  patch_problems: string[] | null;
  review: CodeReview | null;
}

export interface CodeReview {
  verdict: "APPROVE" | "REQUEST_CHANGES" | "INSUFFICIENT";
  risk: "LOW" | "MEDIUM" | "HIGH";
  comments: string[];
  git_apply_check: { applies: boolean; output: string } | null;
}

export interface Approval {
  id: number;
  action_id: number | null;
  action_type: string;
  decision: "APPROVE" | "REJECT";
  actor: string;
  comment: string | null;
  status: string;
  result: unknown;
  created_at: string;
}

export interface Run {
  id: number;
  status: string;
  category: string | null;
  confidence: number | null;
  executed_actions: unknown;
  actor: string | null;
  created_at: string;
}

export interface RootCause {
  category?: string;
  confidence?: number;
  summary?: string;
  method?: string;
  signature?: { id?: string; title?: string } | null;
  primary_error?: unknown;
  failing_step?: unknown;
  runbooks?: string[];
  evidence_refs?: string[];
}

export interface Snapshot {
  event?: { title?: string; subject?: string; status?: string; links?: Record<string, string>; [k: string]: unknown };
  root_cause?: RootCause;
  severity?: string;
  status?: string;
}

export interface LlmCall {
  id: number;
  ts: string;
  role: string;
  purpose: string | null;
  model: string;
  hosted: boolean | null;
  verdict: "ALLOWED" | "WITHHELD" | "BLOCKED" | "OUTPUT_REJECTED" | "FAILED";
  reason: string | null;
  findings: Record<string, number> | null;
  withheld: number;
  prompt_chars: number | null;
  prompt: string | null;
  response: string | null;
  duration_s: number | null;
}

export interface TimelineItem {
  key: string;
  at: string;
  title: string;
  detail: string | null;
  status: string | null;
}

export interface IncidentDetail extends IncidentSummary {
  app_id: string;
  app_name: string;
  artifacts_uri: string | null;
  snapshot: Snapshot | null;
  actions: Action[];
  approvals: Approval[];
  runs: Run[];
  timeline: TimelineItem[];
}

export interface AgentEvent {
  id: number;
  app_id: string;
  incident_id: string | null;
  ts: string;
  elapsed_s: number | null;
  node: string | null;
  kind: string | null;
  message: string | null;
  duration_s: number | null;
  data: Record<string, unknown> | null;
}

export interface RecentRun {
  incident_id: string;
  status: string;
  category: string | null;
  confidence: number | null;
  created_at: string;
  subject: string | null;
  title: string | null;
}

export interface EvidenceItem {
  id?: string;
  source?: string;
  kind?: string;
  summary?: string;
  data?: unknown;
}
