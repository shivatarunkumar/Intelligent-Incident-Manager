import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { fetchText, fileUrl, useIncident } from "../api/client";
import type { Action, EvidenceItem, IncidentDetail as Incident } from "../api/types";
import { ApproveDialog } from "../components/ApproveDialog";
import { Guardrails } from "../components/Guardrails";
import { DiffView } from "../components/DiffView";
import { IncidentMarkdown } from "../components/MarkdownView";
import { StatusBadge } from "../components/StatusBadge";
import { dateTime, dateTimeSeconds, gap, human, percent, shortId } from "../util/format";

const TABS = ["Summary", "Timeline", "Report", "Change request", "Actions & approvals", "Evidence", "Guardrails", "Trace", "History"] as const;
type Tab = (typeof TABS)[number];

export function IncidentDetail() {
  const { appId = "", incidentId = "" } = useParams();
  const { data: incident, isLoading, error } = useIncident(incidentId);
  const pending = incident?.actions.filter((a) => a.state === "PENDING" && a.decision === "NEEDS_HUMAN") ?? [];
  const [tab, setTab] = useState<Tab>("Summary");
  const occurred = incident?.timeline.find((t) => t.key === "occurred");

  if (isLoading) return <div className="page"><p className="muted">Loading incident…</p></div>;
  if (error || !incident) return <div className="page"><p className="error">{(error as Error)?.message ?? "Not found"}</p></div>;

  return (
    <div className="page">
      <nav className="crumbs">
        <Link to="/">Dashboard</Link> / <Link to={`/apps/${appId}`}>{incident.app_name}</Link> / {shortId(incidentId)}
      </nav>
      <header className="page-head incident-head">
        <div className="incident-title">
          <h1 className="job-id">Job {incident.incident_id}</h1>
          <p className="muted">{incident.subject ?? "—"} · {incident.title}</p>
          <div className="row wrap">
            <StatusBadge value={incident.status} />
            <span className="chip">Root cause: <strong>{human(incident.category)}</strong></span>
            <span className="chip">Confidence: <strong>{percent(incident.confidence)}</strong></span>
            <span className="chip">Severity: <strong>{incident.severity ?? "—"}</strong></span>
            <span className="chip">Source status: <strong>{human(incident.event_status)}</strong></span>
          </div>
          <div className="incident-times">
            {occurred && <span>Happened <strong>{dateTime(occurred.at)}</strong></span>}
            <span>Created <strong>{dateTime(incident.created_at)}</strong></span>
            <span>Updated <strong>{dateTime(incident.updated_at)}</strong></span>
          </div>
        </div>
        <div className="row incident-buttons">
          <a className="btn" href={fileUrl(incidentId, "report.pdf")} target="_blank" rel="noreferrer">Open PDF report</a>
          <Link className="btn" to={`/apps/${appId}/live?incident=${incidentId}`}>Replay investigation</Link>
        </div>
      </header>

      {pending.length > 0 && (
        <div className="callout warn">
          <strong>{pending.length} action(s) need your approval.</strong>{" "}
          <button className="link" onClick={() => setTab("Actions & approvals")}>Review now →</button>
        </div>
      )}

      <div className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "active" : ""} onClick={() => setTab(t)}>
            {t}{t === "Actions & approvals" && pending.length > 0 ? ` (${pending.length})` : ""}
          </button>
        ))}
      </div>

      <section className="tab-body">
        {tab === "Summary" && <Summary incident={incident} />}
        {tab === "Timeline" && <Timeline incident={incident} />}
        {tab === "Report" && (
          <div className="pdf-wrap">
            <iframe title="Incident report" src={fileUrl(incidentId, "report.pdf")} className="pdf" />
            <p className="muted small">
              Can't see it? <a href={fileUrl(incidentId, "report.pdf")} target="_blank" rel="noreferrer">Open the PDF</a>
              {" "}or read the <button className="link" onClick={() => setTab("Trace")}>text version</button>.
            </p>
          </div>
        )}
        {tab === "Change request" && <IncidentMarkdown incidentId={incidentId} name="change.md" />}
        {tab === "Actions & approvals" && <Actions incident={incident} />}
        {tab === "Evidence" && <Evidence incidentId={incidentId} />}
        {tab === "Guardrails" && <Guardrails incidentId={incidentId} />}
        {tab === "Trace" && (
          <>
            <h3>Full report (text)</h3>
            <IncidentMarkdown incidentId={incidentId} name="report.md" />
            <h3>Investigation trace</h3>
            <IncidentMarkdown incidentId={incidentId} name="trace.md" />
          </>
        )}
        {tab === "History" && <History incident={incident} />}
      </section>
    </div>
  );
}

function Summary({ incident }: { incident: Incident }) {
  const rc = incident.snapshot?.root_cause ?? {};
  const links = incident.snapshot?.event?.links ?? {};
  return (
    <div className="grid-2">
      <div className="card">
        <h3>Root cause</h3>
        <p className="lead">{rc.summary ?? incident.root_cause ?? "—"}</p>
        <dl className="facts">
          <dt>Category</dt><dd>{human(rc.category)} ({percent(rc.confidence)})</dd>
          <dt>How it was decided</dt><dd>{human(rc.method)}</dd>
          {rc.signature?.id && (<><dt>Matched signature</dt><dd><code>{rc.signature.id}</code></dd></>)}
          {rc.failing_step !== undefined && rc.failing_step !== null && (
            <><dt>Failing step</dt><dd>{typeof rc.failing_step === "string" ? rc.failing_step : JSON.stringify(rc.failing_step)}</dd></>
          )}
          {!!rc.runbooks?.length && (<><dt>Runbooks</dt><dd>{rc.runbooks.join(", ")}</dd></>)}
        </dl>
      </div>
      <div className="card">
        <h3>What the agent did</h3>
        <ul className="plain">
          {incident.actions.map((a) => (
            <li key={a.id}>
              <StatusBadge value={a.state} /> <strong>{human(a.type)}</strong>
              <div className="muted small">{a.description}</div>
            </li>
          ))}
          {incident.actions.length === 0 && <li className="muted">No actions planned.</li>}
        </ul>
        {Object.keys(links).length > 0 && (
          <>
            <h3>Links</h3>
            <ul className="plain">
              {Object.entries(links).map(([k, v]) => (
                <li key={k}><a href={String(v)} target="_blank" rel="noreferrer">{human(k)}</a></li>
              ))}
            </ul>
          </>
        )}
      </div>
    </div>
  );
}

function Timeline({ incident }: { incident: Incident }) {
  const items = incident.timeline;
  return (
    <div className="card">
      <ol className="timeline">
        {items.map((t, i) => {
          const since = i > 0 ? gap(items[i - 1].at, t.at) : "";
          return (
            <li key={i} className={t.key}>
              <div className="timeline-when">
                <time dateTime={t.at}>{dateTimeSeconds(t.at)}</time>
                {since && <div className="muted small">+{since}</div>}
              </div>
              <div className="timeline-what">
                <div className="row wrap"><strong>{t.title}</strong>{t.status && <StatusBadge value={t.status} />}</div>
                {t.detail && <div className="muted small">{t.detail}</div>}
              </div>
            </li>
          );
        })}
      </ol>
      <p className="muted small">Times are in your local time zone.</p>
    </div>
  );
}

function Actions({ incident }: { incident: Incident }) {
  const [dialog, setDialog] = useState<{ action: Action; decision: "approve" | "reject"; mode?: "execute" | "proposal" } | null>(null);
  return (
    <div>
      {incident.actions.map((a) => {
        const pending = a.state === "PENDING" && a.decision === "NEEDS_HUMAN";
        return (
          <article key={a.id} className={`card action ${pending ? "pending" : ""}`}>
            <div className="row between">
              <h3>{a.seq + 1}. {human(a.type)}</h3>
              <StatusBadge value={a.state} />
            </div>
            <p>{a.description}</p>
            {!!a.steps?.length && (
              <ol className="steps">{a.steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
            )}
            {a.type === "PROPOSE_CODE_CHANGE" && <CodeChange incidentId={incident.incident_id} action={a} />}
            {a.params && Object.keys(a.params).length > 0 && <pre className="params">{JSON.stringify(a.params, null, 2)}</pre>}
            <p className="muted small">
              Policy: <StatusBadge value={a.decision} /> {a.reasons?.join("; ")}
            </p>
            {a.result !== null && a.result !== undefined && (
              <details><summary>Result</summary><pre className="params">{JSON.stringify(a.result, null, 2)}</pre></details>
            )}
            {pending && (
              <div className="row end">
                <button className="btn danger" onClick={() => setDialog({ action: a, decision: "reject" })}>Reject</button>
                <button className="btn primary" onClick={() => setDialog({ action: a, decision: "approve" })}>Approve and run</button>
              </div>
            )}
            {a.type.startsWith("PROPOSE_") && a.state === "INFO" && (
              <div className="row end">
                <span className="muted small">Recorded only: the agent never applies proposals.</span>
                <button className="btn danger" onClick={() => setDialog({ action: a, decision: "reject", mode: "proposal" })}>
                  Reject proposal
                </button>
                <button className="btn primary" onClick={() => setDialog({ action: a, decision: "approve", mode: "proposal" })}>
                  Accept proposal
                </button>
              </div>
            )}
          </article>
        );
      })}
      {incident.actions.length === 0 && <p className="muted">No actions planned for this incident.</p>}

      <h3>Decisions</h3>
      {incident.approvals.length === 0 ? (
        <p className="muted">No human decisions yet.</p>
      ) : (
        <table className="table">
          <thead><tr><th>When</th><th>Who</th><th>Decision</th><th>Action</th><th>Outcome</th><th>Comment</th></tr></thead>
          <tbody>
            {incident.approvals.map((p) => (
              <tr key={p.id}>
                <td className="nowrap">{dateTime(p.created_at)}</td>
                <td>{p.actor}</td>
                <td>{human(p.decision)}</td>
                <td>{human(p.action_type)}</td>
                <td><StatusBadge value={p.status} /></td>
                <td>{p.comment ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {dialog && (
        <ApproveDialog incidentId={incident.incident_id} action={dialog.action} decision={dialog.decision}
                       mode={dialog.mode} onClose={() => setDialog(null)} />
      )}
    </div>
  );
}

function CodeChange({ incidentId, action }: { incidentId: string; action: Action }) {
  const [copied, setCopied] = useState(false);
  if (!action.patch) {
    return (
      <div className="callout">
        <strong>No code change generated.</strong>{" "}
        {action.patch_problems?.length
          ? `The model's edits didn't validate: ${action.patch_problems.join("; ")}`
          : "Enable features.generate_patches and set DFA_PIPELINE_REPO in Sherlock/.env, then replay the incident."}
      </div>
    );
  }
  const patchName = `incident-${incidentId.slice(0, 8)}.patch`;
  const download = () => {
    const url = URL.createObjectURL(new Blob([action.patch ?? ""], { type: "text/x-diff" }));
    const link = Object.assign(document.createElement("a"), { href: url, download: patchName });
    link.click();
    URL.revokeObjectURL(url);
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(action.patch ?? "");
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard unavailable */
    }
  };
  const review = action.review;
  return (
    <div className="code-change">
      <div className="row between wrap">
        <h4>Recommended code change</h4>
        <div className="row">
          <button className="btn small" onClick={copy}>{copied ? "Copied" : "Copy patch"}</button>
          <button className="btn small" onClick={download}>Download .patch</button>
        </div>
      </div>
      {action.patch_explanation && <p>{action.patch_explanation}</p>}
      {review && (
        <div className="review">
          <StatusBadge value={review.verdict} /> <span className="chip">Risk: {human(review.risk)}</span>{" "}
          {review.git_apply_check && (
            <span className={`chip ${review.git_apply_check.applies ? "" : "warn"}`}>
              git apply --check: {review.git_apply_check.applies ? "applies cleanly" : "does not apply"}
            </span>
          )}
          {!!review.comments?.length && (
            <ul className="small">{review.comments.map((c, i) => <li key={i}>{c}</li>)}</ul>
          )}
        </div>
      )}
      <DiffView diff={action.patch} />
      <details className="small">
        <summary>How to apply it</summary>
        <pre className="params">{`cd dataflow-agent            # the pipeline repo
git checkout -b fix/incident-${incidentId.slice(0, 8)}
git apply ${patchName}
make test                     # then commit, push and open a pull request`}</pre>
      </details>
    </div>
  );
}

function Evidence({ incidentId }: { incidentId: string }) {
  const { data, error, isLoading } = useQuery({
    queryKey: ["file", incidentId, "evidence.json"],
    queryFn: async () => JSON.parse(await fetchText(incidentId, "evidence.json")) as EvidenceItem[],
  });
  if (isLoading) return <p className="muted">Loading evidence…</p>;
  if (error) return <p className="muted">{(error as Error).message}</p>;
  return (
    <div>
      {data?.map((e, i) => (
        <details key={e.id ?? i} className="evidence">
          <summary>
            <code>{e.id ?? i}</code> <span className="chip">{e.source}</span> <strong>{e.kind}</strong>
            <div className="muted small">{e.summary}</div>
          </summary>
          <pre className="params">{JSON.stringify(e.data, null, 2)}</pre>
        </details>
      ))}
      {data?.length === 0 && <p className="muted">No evidence recorded.</p>}
    </div>
  );
}

function History({ incident }: { incident: Incident }) {
  return (
    <table className="table">
      <thead><tr><th>When</th><th>By</th><th>Status</th><th>Root cause</th><th>Confidence</th></tr></thead>
      <tbody>
        {incident.runs.map((r) => (
          <tr key={r.id}>
            <td className="nowrap">{dateTime(r.created_at)}</td>
            <td>{r.actor ?? "—"}</td>
            <td><StatusBadge value={r.status} /></td>
            <td>{human(r.category)}</td>
            <td>{percent(r.confidence)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
