import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useApplication, useIncidents, type IncidentFilters } from "../api/client";
import { AgentBadge, StatusBadge } from "../components/StatusBadge";
import { dateTime, human, percent, shortId } from "../util/format";

const STATUSES = ["AWAITING_HUMAN", "AUTO_RESOLVED", "APPROVED_BY_HUMAN", "REJECTED_BY_HUMAN", "NO_INCIDENT", "ERROR"];
const CATEGORIES = ["TRANSIENT_INFRA", "DATA_QUALITY", "CODE_BUG", "CONFIG", "UNKNOWN", "NO_INCIDENT"];

export function IncidentManager() {
  const { appId = "" } = useParams();
  const navigate = useNavigate();
  const [filters, setFilters] = useState<IncidentFilters>({});
  const app = useApplication(appId);
  const { data, isLoading, error } = useIncidents(appId, filters);
  const set = (patch: Partial<IncidentFilters>) => setFilters((f) => ({ ...f, ...patch }));

  return (
    <div className="page">
      <nav className="crumbs"><Link to="/">Dashboard</Link> / {app.data?.name ?? appId}</nav>
      <header className="page-head">
        <div>
          <h1>{app.data?.name ?? appId} <span className="muted thin">incident manager</span></h1>
          {app.data && <AgentBadge state={app.data.agent_state} online={app.data.agent_online} />}
        </div>
        <Link className="btn" to={`/apps/${appId}/live`}>Live monitor</Link>
      </header>

      <div className="filters">
        <input placeholder="Search file, title, root cause, id…" value={filters.q ?? ""}
               onChange={(e) => set({ q: e.target.value || undefined })} />
        <select value={filters.status ?? ""} onChange={(e) => set({ status: e.target.value || undefined })}>
          <option value="">All statuses</option>
          {STATUSES.map((s) => <option key={s} value={s}>{human(s)}</option>)}
        </select>
        <select value={filters.category ?? ""} onChange={(e) => set({ category: e.target.value || undefined })}>
          <option value="">All root causes</option>
          {CATEGORIES.map((c) => <option key={c} value={c}>{human(c)}</option>)}
        </select>
        <label className="toggle">
          <input type="checkbox" checked={!!filters.awaiting} onChange={(e) => set({ awaiting: e.target.checked })} />
          Awaiting approval only
        </label>
      </div>

      {isLoading && <p className="muted">Loading incidents…</p>}
      {error && <p className="error">{(error as Error).message}</p>}
      {data && data.items.length === 0 && (
        <div className="empty"><p className="muted">No incidents match.</p></div>
      )}
      {data && data.items.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Updated</th><th>Incident</th><th>Status</th><th>Root cause</th><th>Confidence</th>
                <th>Severity</th><th>Approvals</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((i) => (
                <tr key={i.incident_id} className="clickable"
                    onClick={() => navigate(`/apps/${appId}/incidents/${i.incident_id}`)}>
                  <td className="nowrap">{dateTime(i.updated_at)}</td>
                  <td>
                    <div className="strong">{i.subject ?? i.title ?? shortId(i.incident_id)}</div>
                    <div className="muted small">{shortId(i.incident_id)} · {human(i.event_status)}</div>
                  </td>
                  <td><StatusBadge value={i.status} /></td>
                  <td>
                    <div>{human(i.category)}</div>
                    <div className="muted small clamp">{i.root_cause}</div>
                  </td>
                  <td>{percent(i.confidence)}</td>
                  <td>{i.severity ?? "—"}</td>
                  <td>{i.pending_approvals > 0 ? <span className="badge warn">{i.pending_approvals} pending</span> : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="muted small">{data.total} incident(s)</p>
        </div>
      )}
    </div>
  );
}
