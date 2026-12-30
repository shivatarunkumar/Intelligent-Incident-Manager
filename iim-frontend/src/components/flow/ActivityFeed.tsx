import { useState } from "react";
import type { AgentEvent } from "../../api/types";
import { clock, duration } from "../../util/format";
import { NODES, nodeId } from "./model";

const ICON: Record<string, string> = {
  start: "▶",
  end: "■",
  tool: "🔎",
  llm: "🧠",
  signature: "🧩",
  decision: "⚖",
  execution: "⚙",
  note: "•",
  guard: "🛡",
  error: "✕",
};

const label = (raw: string | null) => NODES.find((n) => n.id === nodeId(raw))?.label ?? raw ?? "agent";

export function ActivityFeed({ events, empty }: { events: AgentEvent[]; empty: string }) {
  const [open, setOpen] = useState<number | null>(null);
  if (!events.length) return <p className="muted feed-empty">{empty}</p>;
  const newestFirst = [...events].reverse();
  return (
    <ol className="feed">
      {newestFirst.map((e) => (
        <li key={e.id} className={`feed-item kind-${e.kind}`} onClick={() => setOpen(open === e.id ? null : e.id)}>
          <span className="feed-icon" aria-hidden>{ICON[e.kind ?? "note"] ?? "•"}</span>
          <div className="feed-body">
            <div className="feed-head">
              <strong>{label(e.node)}</strong>
              <span className="muted">{clock(e.ts)}{e.duration_s ? ` · ${duration(e.duration_s)}` : ""}</span>
            </div>
            <div className="feed-msg">{e.message}</div>
            {open === e.id && e.data && <pre className="params">{JSON.stringify(e.data, null, 2)}</pre>}
          </div>
        </li>
      ))}
    </ol>
  );
}
