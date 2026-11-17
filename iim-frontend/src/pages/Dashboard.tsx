import { Link } from "react-router-dom";
import { useApplications } from "../api/client";
import { AgentBadge } from "../components/StatusBadge";
import { timeAgo } from "../util/format";

export function Dashboard() {
  const { data: apps, isLoading, error } = useApplications();

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Intelligent Incident Manager</h1>
          <p className="muted">Each application runs its own Sherlock agent. Pick one to see its incidents or watch it live.</p>
        </div>
      </header>

      {isLoading && <p className="muted">Loading applications…</p>}
      {error && <p className="error">Could not reach the IIM API: {(error as Error).message}</p>}
      {apps && apps.length === 0 && (
        <div className="empty">
          <h3>No applications yet</h3>
          <p className="muted">
            An application appears here the first time its agent starts with <code>DATABASE_URL</code>,{" "}
            <code>APP_ID</code> and <code>APP_NAME</code> set in <code>Sherlock/.env</code> (<code>make agent-listen</code>).
          </p>
        </div>
      )}

      <div className="cards">
        {apps?.map((app) => (
          <article key={app.app_id} className="card app-card">
            <div className="row between">
              <h2>{app.name}</h2>
              <AgentBadge state={app.agent_state} online={app.agent_online} />
            </div>
            <p className="muted small">
              {app.agent_state === "INVESTIGATING" && app.agent_online
                ? "Investigating an incident right now"
                : `Last incident ${timeAgo(app.last_incident_at)}`}
            </p>
            <div className="stats">
              <Stat value={app.total} label="Incidents" />
              <Stat value={app.pending_approvals} label="Awaiting approval" tone={app.pending_approvals ? "warn" : undefined} />
              <Stat value={app.resolved} label="Resolved" tone="ok" />
              <Stat value={app.errors} label="Agent errors" tone={app.errors ? "bad" : undefined} />
            </div>
            <div className="row">
              <Link className="btn primary" to={`/apps/${app.app_id}`}>Incident manager</Link>
              <Link className="btn" to={`/apps/${app.app_id}/live`}>Live monitor</Link>
            </div>
          </article>
        ))}
      </div>
    </div>
  );
}

function Stat({ value, label, tone }: { value: number; label: string; tone?: string }) {
  return (
    <div className={`stat ${tone ?? ""}`}>
      <div className="stat-value">{value}</div>
      <div className="stat-label">{label}</div>
    </div>
  );
}
