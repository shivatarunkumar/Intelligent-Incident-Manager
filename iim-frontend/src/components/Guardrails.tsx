import { useLlmCalls } from "../api/client";
import type { LlmCall } from "../api/types";
import { dateTimeSeconds, duration, human } from "../util/format";
import { StatusBadge } from "./StatusBadge";

const STUB = /(\[withheld: [^\]\n]*\])/;

/** Every LLM call of an incident: the guardrail verdict and the prompt exactly as it was sent. */
export function Guardrails({ incidentId }: { incidentId: string }) {
  const { data: calls, error, isLoading } = useLlmCalls(incidentId);
  if (isLoading) return <p className="muted">Loading LLM calls…</p>;
  if (error) return <p className="error">{(error as Error).message}</p>;
  if (!calls?.length)
    return <p className="muted">No LLM calls recorded. Incidents investigated before the guardrails were added have none.</p>;

  const withheld = calls.reduce((n, c) => n + c.withheld, 0);
  const stopped = calls.filter((c) => c.verdict === "BLOCKED" || c.verdict === "OUTPUT_REJECTED").length;
  return (
    <div>
      <p>
        {calls.length} LLM call(s) checked · {withheld} withheld entr{withheld === 1 ? "y" : "ies"} across all prompts · {stopped} blocked or rejected
      </p>
      {calls.map((c) => <Call key={c.id} call={c} />)}
    </div>
  );
}

function Call({ call }: { call: LlmCall }) {
  const findings = Object.entries(call.findings ?? {});
  return (
    <details className="evidence">
      <summary>
        <strong>{human(call.role)}</strong> <span className="muted">{human(call.purpose)}</span>{" "}
        <StatusBadge value={call.verdict} />{" "}
        {findings.map(([type, n]) => <span key={type} className="chip warn">{human(type)}{n > 1 ? ` ×${n}` : ""}</span>)}
        <div className="muted small">
          {dateTimeSeconds(call.ts)} · {call.model}
          {call.hosted === null ? "" : call.hosted ? " · hosted model" : " · local model"}
          {call.duration_s ? ` · ${duration(call.duration_s)}` : ""}
          {call.reason ? ` · ${call.reason}` : ""}
        </div>
      </summary>
      <h4>Prompt as sent</h4>
      {call.prompt ? (
        <pre className="params">
          {call.prompt.split(STUB).map((part, i) => (i % 2 ? <mark key={i} className="withheld">{part}</mark> : part))}
        </pre>
      ) : (
        <p className="muted">Not sent, so not stored.</p>
      )}
      <h4>Answer</h4>
      {call.response ? <pre className="params">{call.response}</pre> : (
        <p className="muted">{call.verdict === "OUTPUT_REJECTED" ? "Rejected, so not stored." : "No answer."}</p>
      )}
    </details>
  );
}
