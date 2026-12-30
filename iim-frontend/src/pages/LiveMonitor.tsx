import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import {
  fetchIncidentEvents,
  useAgentStatus,
  useApplication,
  useIncident,
  useRecentRuns,
} from "../api/client";
import { useLiveStream } from "../api/live";
import type { AgentEvent, AgentStatus } from "../api/types";
import { ActivityFeed } from "../components/flow/ActivityFeed";
import { AgentFlow } from "../components/flow/AgentFlow";
import { deriveFlow, nodeId, NODES } from "../components/flow/model";
import { AgentBadge, StatusBadge } from "../components/StatusBadge";
import { duration, human, percent, shortId, timeAgo } from "../util/format";

type Speed = 1 | 4 | 0; // 0 = instant

function merge(a: AgentEvent[], b: AgentEvent[]): AgentEvent[] {
  const byId = new Map<number, AgentEvent>();
  for (const e of [...a, ...b]) byId.set(e.id, e);
  return [...byId.values()].sort((x, y) => x.id - y.id);
}

export function LiveMonitor() {
  const { appId = "" } = useParams();
  const [search, setSearch] = useSearchParams();
  const replayId = search.get("incident");
  const queryClient = useQueryClient();
  const app = useApplication(appId);
  const statusQuery = useAgentStatus(appId);
  const runs = useRecentRuns(appId);

  const [status, setStatus] = useState<AgentStatus | null>(null);
  const [incidentId, setIncidentId] = useState<string | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const loading = useRef<string | null>(null);

  // Replay state
  const [cursor, setCursor] = useState(0);
  const [playing, setPlaying] = useState(true);
  const [speed, setSpeed] = useState<Speed>(4);
  const replaying = !!replayId;

  useEffect(() => {
    if (statusQuery.data) setStatus(statusQuery.data);
  }, [statusQuery.data]);

  // Which investigation to show: the replayed one, or the one running now. A finished one stays on screen until
  // "Clear" (or the next incident); past runs are under "Recent investigations" (Replay).
  useEffect(() => {
    if (replayId) setIncidentId(replayId);
    else if (status?.state === "INVESTIGATING" && status.incident_id) setIncidentId(status.incident_id);
  }, [replayId, status?.state, status?.incident_id]);

  const clear = () => {
    loading.current = null;
    setIncidentId(null);
    setEvents([]);
    setSelected(null);
  };

  // Load the stored events of that investigation (live events are merged in as they arrive).
  useEffect(() => {
    if (!incidentId) return;
    loading.current = incidentId;
    setEvents([]);
    setCursor(0);
    setPlaying(true);
    fetchIncidentEvents(incidentId)
      .then((stored) => {
        if (loading.current === incidentId) setEvents((current) => merge(stored, current));
      })
      .catch(() => undefined);
  }, [incidentId]);

  const onEvent = useCallback(
    (e: AgentEvent) => {
      if (replaying || !e.incident_id) return;
      if (e.incident_id === incidentId) setEvents((current) => merge(current, [e]));
      else if (e.node === "intake" && e.kind === "start") setIncidentId(e.incident_id); // a new incident arrived
    },
    [replaying, incidentId],
  );
  const onStatus = useCallback(
    (s: AgentStatus) => {
      setStatus(s);
      if (s.state !== "INVESTIGATING") {
        queryClient.invalidateQueries({ queryKey: ["runs", appId] });
        queryClient.invalidateQueries({ queryKey: ["incident"] });
      }
    },
    [appId, queryClient],
  );
  const connected = useLiveStream(appId, onEvent, onStatus);

  // Replay: step through the stored events, keeping their real rhythm (sped up).
  useEffect(() => {
    if (!replaying || !playing || cursor >= events.length) return;
    if (speed === 0) {
      setCursor(events.length);
      return;
    }
    const gap = cursor === 0 ? 0 : ((events[cursor].elapsed_s ?? 0) - (events[cursor - 1].elapsed_s ?? 0)) * 1000;
    const delay = Math.min(Math.max(gap / speed, 120), 1500);
    const timer = setTimeout(() => setCursor((c) => c + 1), delay);
    return () => clearTimeout(timer);
  }, [replaying, playing, cursor, events, speed]);

  const shown = replaying ? events.slice(0, cursor) : events;
  const flow = useMemo(() => deriveFlow(shown), [shown]);
  const focus = selected ?? flow.active;
  const focusNode = NODES.find((n) => n.id === focus);
  const focusEvents = focus ? shown.filter((e) => nodeId(e.node) === focus) : [];
  const elapsed = shown.length ? shown[shown.length - 1].elapsed_s : null;
  const online = status?.online ?? false;
  const live = !replaying && status?.state === "INVESTIGATING" && status.incident_id === incidentId;

  return (
    <div className="page wide">
      <nav className="crumbs">
        <Link to="/">Dashboard</Link> / <Link to={`/apps/${appId}`}>{app.data?.name ?? appId}</Link> / Live monitor
      </nav>

      <header className="page-head">
        <div>
          <h1>{app.data?.name ?? appId} <span className="muted thin">live agent monitor</span></h1>
          <div className="row wrap">
            <AgentBadge state={status?.state} online={online} />
            <span className={`chip ${connected ? "" : "warn"}`}>{connected ? "Live stream connected" : "Reconnecting…"}</span>
            {status?.heartbeat_at && <span className="chip">Heartbeat {timeAgo(status.heartbeat_at)}</span>}
            {status?.host && <span className="chip">Host {status.host}</span>}
          </div>
        </div>
        {replaying && (
          <div className="replay-controls">
            <span className="chip accent">Replay</span>
            <button className="btn" onClick={() => setPlaying((p) => !p)}>{playing ? "Pause" : "Play"}</button>
            <button className="btn" onClick={() => { setCursor(0); setPlaying(true); }}>Restart</button>
            {([1, 4, 0] as Speed[]).map((s) => (
              <button key={s} className={`btn ${speed === s ? "primary" : ""}`} onClick={() => setSpeed(s)}>
                {s === 0 ? "Instant" : `${s}×`}
              </button>
            ))}
            <button className="btn" onClick={() => { setSearch({}); clear(); }}>Back to live</button>
          </div>
        )}
      </header>

      <CurrentIncident incidentId={incidentId} live={live} finished={flow.finished} failed={flow.failed}
                       elapsed={elapsed} appId={appId} waiting={!replaying && !live && !incidentId}
                       onClear={!replaying && !live && incidentId ? clear : undefined} />

      <div className="card flow-card">
        <AgentFlow flow={flow} selected={focus} onSelect={(id) => setSelected(selected === id ? null : id)} />
        <div className="legend">
          <span><i className="lg idle" /> Not reached</span>
          <span><i className="lg active" /> Working</span>
          <span><i className="lg done" /> Done</span>
          <span><i className="lg error" /> Failed</span>
          <span>🛡 Guardrail: entries withheld from the LLM, or calls stopped</span>
          <span className="muted">Click a step to see what it did.</span>
        </div>
      </div>

      <div className="grid-2 monitor-bottom">
        <div className="card">
          <h3>{focusNode ? (selected ? focusNode.label : `Now: ${focusNode.label}`) : flow.finished ? "Finished" : "Waiting"}</h3>
          {focusNode ? (
            <>
              <p className="muted">{focusNode.detail}{focusNode.systems.length ? ` · ${focusNode.systems.join(", ")}` : ""}</p>
              <p className="lead">{flow.nodes[focusNode.id].last ?? "Starting…"}</p>
              <p className="muted small">
                {flow.nodes[focusNode.id].steps} step(s)
                {flow.nodes[focusNode.id].duration !== null ? ` · ${duration(flow.nodes[focusNode.id].duration)}` : ""}
                {flow.nodes[focusNode.id].runs > 1 ? ` · ran ${flow.nodes[focusNode.id].runs}×` : ""}
              </p>
              <ActivityFeed events={focusEvents} empty="No steps recorded for this box yet." />
            </>
          ) : (
            <p className="muted">
              {flow.finished ? "The investigation is complete. Pick a step in the diagram to see what it did." : "The agent will light up the diagram as soon as an incident arrives."}
            </p>
          )}
        </div>
        <div className="card">
          <h3>Live activity</h3>
          <ActivityFeed events={shown} empty={online ? "Waiting for the next incident…" : "Agent offline. Start it with make agent-listen."} />
        </div>
      </div>

      <div className="card">
        <h3>Recent investigations</h3>
        {runs.data?.length ? (
          <table className="table">
            <tbody>
              {runs.data.map((r) => (
                <tr key={r.incident_id} className={r.incident_id === incidentId ? "selected" : ""}>
                  <td className="nowrap">{timeAgo(r.created_at)}</td>
                  <td>
                    <code>{r.incident_id}</code>
                    {r.subject && <div className="muted small">{r.subject}</div>}
                  </td>
                  <td><StatusBadge value={r.status} /></td>
                  <td>{human(r.category)} ({percent(r.confidence)})</td>
                  <td className="row end">
                    <button className="btn small" onClick={() => setSearch({ incident: r.incident_id })}>Replay</button>
                    <Link className="btn small" to={`/apps/${appId}/incidents/${r.incident_id}`}>Open</Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="muted">No investigations yet.</p>
        )}
      </div>
    </div>
  );
}

function CurrentIncident({ incidentId, live, finished, failed, elapsed, appId, waiting, onClear }: {
  incidentId: string | null;
  live: boolean;
  finished: boolean;
  failed: boolean;
  elapsed: number | null;
  appId: string;
  waiting: boolean;
  onClear?: () => void;
}) {
  const { data } = useIncident(incidentId ?? "", !!incidentId);
  if (waiting || !incidentId) {
    return <div className="callout"><span className="dot pulse" /> Waiting for incidents…</div>;
  }
  const incident = data && data.incident_id === incidentId ? data : null;
  const tone = live ? "accent" : failed ? "bad" : finished ? "ok" : "";
  return (
    <div className={`callout ${tone}`}>
      <div className="row between wrap">
        <div>
          <strong>{live ? "Investigating" : finished ? "Investigated" : failed ? "Agent error" : "Investigation"}:</strong>{" "}
          job <code>{incidentId}</code>
          {incident?.subject && <span className="muted"> · {incident.subject}</span>}
          {elapsed !== null && <span className="muted"> · {duration(elapsed)}</span>}
          {finished && incident && (
            <div className="small">
              Outcome <StatusBadge value={incident.status} /> · {human(incident.category)} ({percent(incident.confidence)}) ·{" "}
              {incident.root_cause}
            </div>
          )}
        </div>
        <div className="row">
          <Link className="btn small" to={`/apps/${appId}/incidents/${incidentId}`}>Open incident</Link>
          {onClear && (
            <button className="btn small" onClick={onClear} title="Back to waiting for the next incident">
              Clear
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
