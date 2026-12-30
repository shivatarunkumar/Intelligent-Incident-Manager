import { EDGES, NODES, type FlowNode, type FlowState } from "./model";
import { duration } from "../../util/format";

const W = 180; // node box
const H = 80;
const SYSTEMS_PER_LINE = 2;

/** "Airflow · Dataflow" / "Logging · GCS": long system lists wrap instead of running out of the box. */
function systemLines(systems: string[]): string[] {
  const lines: string[] = [];
  for (let i = 0; i < systems.length; i += SYSTEMS_PER_LINE) lines.push(systems.slice(i, i + SYSTEMS_PER_LINE).join(" · "));
  return lines;
}

type Point = { x: number; y: number };

function anchors(a: FlowNode, b: FlowNode): [Point, Point] {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  if (Math.abs(dx) >= Math.abs(dy)) {
    const s = Math.sign(dx) || 1;
    return [{ x: a.x + (s * W) / 2, y: a.y }, { x: b.x - (s * W) / 2, y: b.y }];
  }
  const s = Math.sign(dy) || 1;
  return [{ x: a.x, y: a.y + (s * H) / 2 }, { x: b.x, y: b.y - (s * H) / 2 }];
}

function edgePath(a: FlowNode, b: FlowNode, loop?: boolean): string {
  if (loop) {
    // up and over, back to the gatherers: "need more evidence"
    const from = { x: a.x, y: a.y - H / 2 };
    const to = { x: b.x + 40, y: b.y - H / 2 };
    return `M ${from.x} ${from.y} C ${from.x} ${from.y - 70}, ${to.x} ${to.y - 70}, ${to.x} ${to.y}`;
  }
  const [p, q] = anchors(a, b);
  if (Math.abs(q.x - p.x) >= Math.abs(q.y - p.y)) {
    const mx = (p.x + q.x) / 2;
    return `M ${p.x} ${p.y} C ${mx} ${p.y}, ${mx} ${q.y}, ${q.x} ${q.y}`;
  }
  const my = (p.y + q.y) / 2;
  return `M ${p.x} ${p.y} C ${p.x} ${my}, ${q.x} ${my}, ${q.x} ${q.y}`;
}

const byId = Object.fromEntries(NODES.map((n) => [n.id, n]));

export function AgentFlow({ flow, onSelect, selected }: {
  flow: FlowState;
  onSelect?: (id: string) => void;
  selected?: string | null;
}) {
  return (
    <svg className="flow" viewBox="0 -60 1300 490" role="img" aria-label="Agent workflow">
      <defs>
        {(["idle", "taken", "flow"] as const).map((k) => (
          <marker key={k} id={`arrow-${k}`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7"
                  orient="auto-start-reverse">
            <path d="M0,0 L10,5 L0,10 z" style={{ fill: `var(--edge-${k})` }} />
          </marker>
        ))}
      </defs>

      {EDGES.map((e) => {
        const a = byId[e.from];
        const b = byId[e.to];
        const from = flow.nodes[e.from];
        const to = flow.nodes[e.to];
        const taken = from.status === "done" && to.status !== "idle" && (!e.loop || flow.loops > 0);
        const flowing = from.status === "done" && to.status === "active" && (!e.loop || flow.loops > 0);
        const kind = flowing ? "flow" : taken ? "taken" : "idle";
        const d = edgePath(a, b, e.loop);
        return (
          <g key={`${e.from}-${e.to}`}>
            <path d={d} className={`edge ${kind}${e.loop ? " loop" : ""}`} markerEnd={`url(#arrow-${kind})`} />
            {e.loop && (
              <text x={(a.x + b.x) / 2 + 20} y={b.y - H / 2 - 48} className="edge-label" textAnchor="middle">
                more evidence{flow.loops > 0 ? ` ×${flow.loops}` : ""}
              </text>
            )}
            {flowing && (
              <circle r="5" className="packet">
                <animateMotion dur="1.1s" repeatCount="indefinite" path={d} />
              </circle>
            )}
          </g>
        );
      })}

      {NODES.map((n) => {
        const s = flow.nodes[n.id];
        return (
          <g key={n.id} className={`node ${s.status}${selected === n.id ? " selected" : ""}`}
             transform={`translate(${n.x - W / 2}, ${n.y - H / 2})`} onClick={() => onSelect?.(n.id)}>
            <rect width={W} height={H} rx="12" className="box" />
            {s.status === "active" && <rect width={W} height={H} rx="12" className="halo" />}
            <text x="12" y="23" className="label">{n.label}</text>
            <text x="12" y="41" className="detail">{n.detail}</text>
            {systemLines(n.systems).map((line, i) => (
              <text key={i} x="12" y={58 + i * 13} className="systems">{line}</text>
            ))}
            <g transform={`translate(${W - 20}, 18)`}>
              {s.status === "done" && <text className="icon ok" textAnchor="middle" y="5">✓</text>}
              {s.status === "error" && <text className="icon bad" textAnchor="middle" y="5">✕</text>}
              {s.status === "active" && <circle r="7" className="spinner" />}
            </g>
            {s.guarded > 0 && (
              <text x={W - 10} y={H - 10} textAnchor="end" className="guarded">
                🛡 {s.guarded}<title>{`Guardrail: ${s.guarded} withheld or stopped`}</title>
              </text>
            )}
            {s.status === "done" && s.duration !== null && n.id !== "source" && (
              <text x={W / 2} y={H + 15} textAnchor="middle" className="took">{duration(s.duration)}</text>
            )}
          </g>
        );
      })}
    </svg>
  );
}
