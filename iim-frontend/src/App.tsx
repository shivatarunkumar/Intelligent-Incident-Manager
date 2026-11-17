import { Link, Route, Routes } from "react-router-dom";
import { Dashboard } from "./pages/Dashboard";
import { IncidentDetail } from "./pages/IncidentDetail";
import { IncidentManager } from "./pages/IncidentManager";
import { LiveMonitor } from "./pages/LiveMonitor";

export function App() {
  return (
    <>
      <header className="topbar">
        <Link to="/" className="brand">
          <svg width="22" height="22" viewBox="0 0 32 32" aria-hidden>
            <circle cx="14" cy="14" r="9" fill="none" stroke="currentColor" strokeWidth="3" />
            <path d="M21 21l7 7" stroke="currentColor" strokeWidth="3" strokeLinecap="round" />
          </svg>
          Incident Manager
        </Link>
        <span className="muted small">Sherlock agents · RCA · approvals</span>
      </header>
      <main>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/apps/:appId" element={<IncidentManager />} />
          <Route path="/apps/:appId/live" element={<LiveMonitor />} />
          <Route path="/apps/:appId/incidents/:incidentId" element={<IncidentDetail />} />
          <Route path="*" element={<div className="page"><p>Page not found. <Link to="/">Back to the dashboard</Link></p></div>} />
        </Routes>
      </main>
    </>
  );
}
