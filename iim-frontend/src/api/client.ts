import { useQuery } from "@tanstack/react-query";
import type {
  AgentEvent,
  AgentStatus,
  Application,
  IncidentDetail,
  IncidentSummary,
  LlmCall,
  RecentRun,
} from "./types";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail) message = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, message);
  }
  return res.json() as Promise<T>;
}

export const fileUrl = (incidentId: string, name: string) =>
  `/api/incidents/${encodeURIComponent(incidentId)}/files/${name}`;

export async function fetchText(incidentId: string, name: string): Promise<string> {
  const res = await fetch(fileUrl(incidentId, name));
  if (!res.ok) throw new ApiError(res.status, res.status === 404 ? "File not found" : res.statusText);
  return res.text();
}

export interface IncidentFilters {
  status?: string;
  category?: string;
  q?: string;
  awaiting?: boolean;
}

export const useApplications = () =>
  useQuery({
    queryKey: ["applications"],
    queryFn: () => request<Application[]>("/api/applications"),
    refetchInterval: 15000,
  });

export const useApplication = (appId: string) =>
  useQuery({
    queryKey: ["application", appId],
    queryFn: () => request<Application>(`/api/applications/${encodeURIComponent(appId)}`),
    refetchInterval: 15000,
  });

export const useIncidents = (appId: string, filters: IncidentFilters) =>
  useQuery({
    queryKey: ["incidents", appId, filters],
    queryFn: () => {
      const params = new URLSearchParams({ limit: "200" });
      if (filters.status) params.set("status", filters.status);
      if (filters.category) params.set("category", filters.category);
      if (filters.q) params.set("q", filters.q);
      if (filters.awaiting) params.set("awaiting", "true");
      return request<{ total: number; items: IncidentSummary[] }>(
        `/api/applications/${encodeURIComponent(appId)}/incidents?${params}`,
      );
    },
    refetchInterval: 15000,
  });

export const useIncident = (incidentId: string, enabled = true) =>
  useQuery({
    queryKey: ["incident", incidentId],
    queryFn: () => request<IncidentDetail>(`/api/incidents/${encodeURIComponent(incidentId)}`),
    refetchInterval: 15000,
    enabled: enabled && !!incidentId,
  });

export const useLlmCalls = (incidentId: string) =>
  useQuery({
    queryKey: ["llm-calls", incidentId],
    queryFn: () => request<LlmCall[]>(`/api/incidents/${encodeURIComponent(incidentId)}/llm-calls`),
    refetchInterval: 15000,
  });

export const useAgentStatus = (appId: string) =>
  useQuery({
    queryKey: ["status", appId],
    queryFn: () => request<AgentStatus>(`/api/applications/${encodeURIComponent(appId)}/status`),
    refetchInterval: 30000,
  });

export const useRecentRuns = (appId: string) =>
  useQuery({
    queryKey: ["runs", appId],
    queryFn: () => request<RecentRun[]>(`/api/applications/${encodeURIComponent(appId)}/runs?limit=8`),
    refetchInterval: 30000,
  });

export const fetchIncidentEvents = (incidentId: string) =>
  request<AgentEvent[]>(`/api/incidents/${encodeURIComponent(incidentId)}/events`);

export const decideProposal = (
  incidentId: string,
  actionId: number,
  decision: "accept" | "reject",
  actor: string,
  comment: string,
) =>
  request<{ state: string }>(
    `/api/incidents/${encodeURIComponent(incidentId)}/actions/${actionId}/proposal`,
    { method: "POST", body: JSON.stringify({ decision, actor, comment: comment || null }) },
  );

export const decideAction = (
  incidentId: string,
  actionId: number,
  decision: "approve" | "reject",
  actor: string,
  comment: string,
) =>
  request<{ status: string; results: { status: string; result: unknown }[] }>(
    `/api/incidents/${encodeURIComponent(incidentId)}/actions/${actionId}/${decision}`,
    { method: "POST", body: JSON.stringify({ actor, comment: comment || null }) },
  );
