# df-agent — Incident-response multi-agent for the ingestion pipeline

> **Repo move (2026-11-17), see §23.** The agent now lives in `Intelligent-Incident-Manager/Sherlock/` (this folder,
> formerly `dataflow-agent/df-agent/`). Paths below like `df-agent/actions/` now mean `Sherlock/actions/`. The pipeline
> repo (`dataflow-agent`) still owns every GCP resource, including the agent's SA, IAM and `agent_incidents` table.
> **`brain/` is now `knowledge/` (§24)**; older sections keep the old names.

> Status: **v3 (Airflow on Composer 3: top-down Airflow → Dataflow → BigQuery investigation), see §20.** v2 (evidence-first investigation): §19. v1 misdiagnosed a real IAM failure as DATA_QUALITY. v2 makes the root cause come from extracted facts and verification, not from the model's guess.

## 1. Goal
Every failed or rejected ingestion job publishes an error event to Pub/Sub topic `dfa-ingest-errors` (see `project.md` §7a). `df-agent` treats each event as an **incident**, the way an on-call engineer would:

1. **Gathers evidence**, top-down: the Airflow DAG run and its failed task's log, then the Dataflow job, Cloud Logging, audit tables, GCS state, quotas.
2. **Finds the root cause** and classifies it.
3. **Decides what to do.**
   - **Auto-act** only when the cause is a simple transient failure: retry the file, at most 2 times.
   - Otherwise it writes an **incident report** (Markdown + PDF, with evidence and proposed code/data fixes) into `df-agent/actions/<incident_id>/` for a human.
4. **Never deletes** anything: no GCP resources, no table data, no files. This is enforced by IAM and by code, not only by prompts.
5. **Reusable:** the core (graph, agents, policy engine, reporting) is domain-agnostic. This pipeline is one "domain pack".

## 2. Decisions
| Topic | Decision |
|---|---|
| Agent framework | **Google ADK 2.x** (`Workflow`), one session per incident run, stored in SQLite (§26; LangGraph before 2026-12-30) |
| LLM | Configurable per agent role in `config.yaml`: **Ollama** (local, default) or **Claude API** (`ANTHROPIC_API_KEY`). One factory (`init_chat_model`), so switching is config only. |
| Runtime | **Local first**: `make agent-listen` on your Mac pulls `dfa-ingest-errors-sub`. Written so it can later run as a Cloud Run job unchanged. |
| Autonomy | The agent executes **only simple non-code actions** (v1: `RETRY_FILE`). It acts automatically for transient FAILED jobs (max 2 retries per file per 24 h), otherwise only after you approve with `make agent-approve`. Code, config and data changes are always report-only. |
| Models (v1) | Installed Ollama `llama3.2` for all roles, backed by deterministic signature rules (§16). Switch to Claude later via config. |
| Records | `df-agent/actions/<incident_id>/` (report.md, report.pdf, evidence.json, proposed.patch, review.md) **plus** an append-only BigQuery table `file_audit.agent_incidents` (history, retry counting, audit trail) |
| Code changes | **Never applied.** Proposed as a unified diff, reviewed by the code-review agent, saved for a human. |

## 3. Agents and roles
Your six roles, mapped onto a workflow, plus two small code-only nodes (intake and executor):

| Agent | Type | What it does | Tools (all read-only unless noted) |
|---|---|---|---|
| **Incident commander** | the graph itself (code) | Routes between agents, enforces loop limits, tracks state. Being code rather than an LLM makes the flow predictable. | — |
| **Audit agent** | LLM + tools | Pulls and summarises what the audit tables say about the job | `get_job(job_id)`, `get_validation_results(job_id)`, `get_file_history(file_name)` (all attempts/generations), `get_recent_failures(contract, hours)`, `get_agent_history(file_name)` (past incidents/retries) |
| **GCP agent** | LLM + tools | Pulls and summarises platform evidence | `get_airflow_dag_run`, `get_airflow_task_instances`, `get_airflow_task_log` (§20), `find_dataflow_job`, `get_dataflow_job(id)`, `get_dataflow_errors(id)`, `get_logs(preset, id)` with presets `dataflow_errors`, `dataflow_job`, `dataflow_job_all`; `get_gcs_object(path)`, `get_quota(metric)`, `list_active_ingest_jobs`, `check_permission` |
| **Investigator** | LLM (structured output) | Decides the root cause from all evidence and the brain runbooks. Can ask the gatherers for more evidence (max 2 loops). | none (reasons over evidence) |
| **Action agent** (planner) | LLM (structured output) | Drafts the action plan using the playbook for that root-cause category. Can read repo files to draft a code patch. | `read_repo_file(path)`, `list_repo(dir)` (read-only, inside the repo only) |
| **Code-review agent** | LLM + check | Runs only when a patch is proposed. Checks it applies (`git apply --check` in a temp copy), is minimal, and doesn't touch infra/delete logic. Says which tests are impacted. | `git_apply_check(patch)`, `read_repo_file` |
| **Action-review agent** | **policy engine (code) + LLM** | Approves or rejects each action (section 6) | none |
| **Executor** | code only | Carries out **only** approved auto actions. In v1 the only one is `RETRY_FILE`. | `copy_object` (create-only) |

The "GCP agent" doesn't get a shell or arbitrary `gcloud`. Each operation is a typed Python function using the Google client libraries, with fixed queries and filters. An LLM, especially a small local one, can then only ask *what* to fetch, never *how*. That's safer and much more reliable with Ollama models.

## 4. Workflow
```
 Pub/Sub listener (code, 1 incident at a time)
        │ event (schema v1)
        ▼
   ┌─────────┐
   │ intake  │  parse + validate event · incident_id = job_id · dedupe via agent_incidents
   └────┬────┘  (already handled → ack & stop) · create actions/<id>/
        │ fan-out (parallel)
   ┌────┴─────────────┐
   ▼                  ▼
┌──────────┐    ┌──────────┐
│  audit   │    │   gcp    │   each: bounded tool loop (≤ 6 calls) → evidence items + summary
│  agent   │    │  agent   │
└────┬─────┘    └────┬─────┘
     └──────┬────────┘
            ▼
     ┌──────────────┐  needs more evidence? (≤ 2 rounds) ──► back to audit/gcp with specific asks
     │ investigator │
     └──────┬───────┘  RootCause{category, summary, evidence_refs, confidence}
            ▼
     ┌──────────────┐
     │ action agent │  ActionPlan{actions[]} from playbook for the category
     └──────┬───────┘
            │ has PROPOSE_CODE_CHANGE?
            ├──────── yes ──► ┌──────────────┐
            │                 │ code review  │ verdict + comments
            │ ◄───────────────┘──────────────┘
            ▼
     ┌──────────────────────────────────────┐
     │ action review                         │ 1) policy engine (deterministic)
     │                                       │ 2) LLM reviewer (can only downgrade)
     └──────┬──────────────────────┬────────┘
   auto-approved                needs human
            ▼                      │
     ┌──────────────┐              │
     │  executor    │ RETRY_FILE   │
     └──────┬───────┘              │
            ▼                      ▼
     ┌─────────────────────────────────────┐
     │ report writer → actions/<id>/        │ report.md · report.pdf · evidence.json · proposed.patch · review.md
     └──────┬──────────────────────────────┘
            ▼
     record → file_audit.agent_incidents (append-only) → ack Pub/Sub message
```

**Failure handling.** If any node crashes, the incident is recorded with status `ERROR`, a partial report is written, and the message is **not acked**. Pub/Sub then redelivers it for another attempt. `make agent-replay` investigates it again from the start; the ADK session keeps the steps of the failed run for inspection.

## 5. Shared state (what flows through the graph)
```python
class IncidentState(TypedDict):
    incident_id: str                 # = job_id
    event: ErrorEvent                # parsed Pub/Sub payload (project.md §7a)
    evidence: list[Evidence]         # {id, source: audit|gcp, kind, summary, data}, appended by gatherers
    evidence_requests: list[str]     # investigator → gatherers ("launcher VM logs around 09:53")
    loops: int                       # evidence rounds used (max 2)
    root_cause: RootCause | None     # category, summary, evidence_refs, confidence
    plan: ActionPlan | None          # actions[] with type, params, rationale
    code_review: CodeReview | None
    decisions: list[ActionDecision]  # per action: AUTO_APPROVED | NEEDS_HUMAN | REJECTED + reasons
    executed: list[ExecutedAction]
    report_paths: dict[str, str]
    status: str                      # OPEN → AUTO_RESOLVED | AWAITING_HUMAN | ERROR
```
Every agent output is a **Pydantic model** via `with_structured_output`. This works with both Ollama (JSON-schema mode) and Claude, and keeps the routing logic in code.

## 6. Action catalog and approval rules
| Action | Meaning | Who can approve |
|---|---|---|
| `RETRY_FILE` | Copy `gs://…/invalid/YYYY/MM/DD/<file>` → `gs://…/landing/<file>`. It's a create-only copy with metadata `retry_of=<job_id>` and `retry_count=n`, so the normal flow processes it as a new generation. | **Auto**, if all auto rules pass. Otherwise human. |
| `PROPOSE_DATA_FIX` | Describes what's wrong in the file (which rows/columns, expected vs actual) and how to correct it | Human (report) |
| `PROPOSE_CODE_CHANGE` | Unified diff and explanation, reviewed by the code-review agent | Human (report) |
| `PROPOSE_CONFIG_CHANGE` | E.g. raise a quota, change `max_concurrent_jobs`, a contract YAML change | Human (report) |
| `ESCALATE` | Unknown or low-confidence cause; report with open questions | Human (report) |
| `REPORT_ONLY` | Nothing to do (e.g. a duplicate or already-resolved incident) | Auto (no side effects) |

**Auto rules for `RETRY_FILE`** (all must hold, from `brain/policies.yaml`):
- event status is `FAILED` (never `REJECTED`: bad data doesn't fix itself)
- root cause category is `TRANSIENT_INFRA` (quota, launcher VM, worker start-up, timeouts, internal or backend errors)
- confidence ≥ 0.7
- fewer than 2 agent retries for this file name in the last 24 h (from `agent_incidents`)
- the source object exists in `invalid/` and `landing/<file>` does not already exist
- no running Dataflow ingestion job is stuck (avoids piling up retries during an outage)

**Review order:**
1. The **policy engine** (code) rejects any action type outside the catalog and any parameter that isn't a path under the landing bucket. It also rejects any plan text containing destructive intent (delete, drop, truncate, overwrite, rm). Then it assigns AUTO or HUMAN per the rules.
2. The **LLM reviewer** checks that the plan is consistent with the evidence. It can turn AUTO into HUMAN (with a reason), but can never turn HUMAN into AUTO.

## 7. Safety: defense in depth
| Layer | Guarantee |
|---|---|
| **IAM** | The agent runs as a new SA `dfa-agent` (impersonated, even locally). Roles: `logging.viewer`, `dataflow.viewer`, `workflows.viewer`, `bigquery.dataViewer` + `jobUser`, `storage.objectViewer`, **`storage.objectCreator` on the landing bucket only** (can create, can't delete or overwrite), `pubsub.subscriber` on the error subscription, `bigquery.dataEditor` **on the `agent_incidents` table only**. Even a fully misbehaving agent cannot delete anything. |
| **Tools** | Typed allowlist per agent. No shell, no free-form SQL, no generic HTTP. |
| **Policy engine** | Deterministic gate on every action (section 6) |
| **LLM reviewer** | Second opinion, downgrade-only |
| **Code** | Patches are written to files and never applied to the repo |
| **Executor** | Implements only create-only copy. There's no delete or move code path to call. |

## 8. Incident report (what a human gets)
`df-agent/actions/<incident_id>/`:
| File | Content |
|---|---|
| `report.pdf` / `report.md` | Title, severity, status; **summary** (what happened, impact: file, table, rows); **timeline** (landed → registered → Dataflow → failed); **root cause** with confidence and cited evidence; **failed checks** table; **actions**: what was done automatically and what needs a human, step by step; **proposed code change** (diff with review comments); **how to verify**; links (Dataflow job, workflow execution, audit SQL) |
| `evidence.json` | Every evidence item the agents collected (raw + summary) |
| `proposed.patch` | Unified diff, if any (`git apply` it yourself after review) |
| `review.md` | Policy and LLM reviewer decisions per action, plus the code review |

BigQuery `file_audit.agent_incidents` (append-only, one row per state change): `incident_id, job_id, event_status, status, category, confidence, root_cause, actions (JSON), decisions (JSON), executed_actions (JSON), retry_of_job_id, retry_count, report_path, llm_provider, llm_model, created_at`.

## 9. The brain: recommended strategy
Your `brian/` folder (I propose renaming it to `brain/`) is the right idea. To make it work well, especially with local models and small context windows:

1. **Keep it structured and small; retrieve by key rather than RAG.** The event carries `error_code` and `failed_checks[].check_name`, so the graph loads exactly the matching runbook(s). No vector store is needed, and it's predictable.
2. **Layout:**
   ```
   brain/
     system.md              pipeline architecture for agents (flow, components, statuses, where things live), ~1-2 pages
     schemas/               job_metadata.json, validation_metadata.json, agent_incidents.json (+ column semantics)
     runbooks/              one per error: symptoms → how to confirm → likely causes → recommended action
       QUOTA_EXCEEDED.md  DATAFLOW_JOB_FAILED.md  RECON_MISMATCH.md
       header.md  trailer.md  delimiter.md  data_type.md  file_name.md  contract_match.md
     playbooks.yaml         category → allowed action types + templates
     signatures.yaml        known error patterns → category + confidence (deterministic, see §16)
     policies.yaml          action catalog, auto rules, forbidden verbs, limits
     glossary.md            status values, check names, error codes
   ```
3. **Avoid drift.** `brian/project.md` and the schema JSONs are copies, and they'll go stale. I propose `make agent-brain-sync`, which copies `infra/bq/*.json` into `brain/schemas/` and checks that `system.md` references real checks and error codes. A unit test fails if a check name in the pipeline has no runbook.
4. **Write runbooks for the agent:** short and imperative, each with a "how to confirm" list that maps to tool names (e.g. "call `get_dataflow_errors`; look for `QUOTA_EXCEEDED` / `IN_USE_ADDRESSES`").

I'll draft `system.md`, all the runbooks, `playbooks.yaml` and `policies.yaml` from what we built, for you to review.

## 10. Reusability: generic core vs domain pack
```
df-agent/
  df-agent.md                    this document
  config.yaml                    LLM per role, limits, paths, which domain pack to load
  brain/                         domain knowledge (section 9)
  incident_core/                 GENERIC: no pipeline-specific code
    state.py                     IncidentState, Evidence, RootCause, ActionPlan, … (Pydantic)
    graph.py                     builds the StateGraph from a DomainPack
    llm.py                       provider factory (ollama | anthropic) per role
    policy.py                    loads policies.yaml, evaluates plans
    agents/                      investigator, action_planner, action_reviewer, code_reviewer, gatherer (generic tool-loop agent)
    sources/pubsub.py            listener (flow control = 1, ack after record)
    store/                       bigquery.py, local.py (incident records)
    report/                      markdown.py (Jinja), pdf.py (reportlab)
  domains/dataflow_ingest/       DOMAIN PACK for this pipeline
    pack.py                      DomainPack: event parser, gatherer tool sets, executor, brain path
    event_parser.py              ErrorEvent v1 → state
    tools_audit.py               BigQuery read tools
    tools_gcp.py                 Dataflow / Logging / Workflows / GCS / quota read tools
    executor.py                  RETRY_FILE implementation
  actions/                       outputs (git-ignored)
  tests/
```
Adding another incident domain (e.g. a different pipeline, or Cloud Run errors) means writing a new `domains/<name>/` with a parser, tools, an executor and a brain. The graph, agents, policy engine, reporting and listener are reused unchanged.

## 11. LLM configuration
```yaml
# df-agent/config.yaml
llm:
  default:   {provider: ollama, model: "llama3.2", base_url: "http://localhost:11434", temperature: 0}
  roles:                                   # optional per-role overrides, e.g. once Claude is enabled:
    # investigator:   {provider: anthropic, model: "claude-sonnet-5-5"}
    # action_planner: {provider: anthropic, model: "claude-sonnet-5-5"}
    # code_reviewer:  {provider: anthropic, model: "claude-opus-5-5"}
features: {generate_patches: false}        # true only with a strong model (see §16)
limits: {gatherer_tool_calls: 6, evidence_rounds: 2, max_retries_per_file_24h: 2}
domain: dataflow_ingest
```
- **Ollama:** v1 uses the installed `llama3.2` (3B) for every role. It supports tool calling and JSON output; its weak reasoning is compensated by signature rules (§16). `llava` is a vision model and isn't used.
- **Claude:** set `ANTHROPIC_API_KEY` and switch `provider: anthropic` for any role. A good mix is local models for gatherers and Claude for the investigator and code review.
- Each incident records which provider and model each role used (`agent_incidents.llm_*`).

## 12. Infra and Makefile additions
- **Terraform** (`infra/agent.tf`): SA `dfa-agent` + IAM (section 7), table `file_audit.agent_incidents` (`infra/bq/agent_incidents.json`), and your user's `iam.serviceAccountTokenCreator` on `dfa-agent` (for local impersonation). All removed by `make gcs-destroy`.
- **Make targets:**
  | Target | Action |
  |---|---|
  | `make agent-venv` | Separate venv for df-agent (ADK and the Google clients don't mix with the Beam pins) |
  | `make agent-listen` | Long-running listener, one incident at a time, Ctrl-C to stop |
  | `make agent-once` | Process at most one pending error event, then exit |
  | `make agent-approve INCIDENT=…` | Shows the incident's pending non-code actions (v1: `RETRY_FILE`), asks you to confirm each, executes them via the executor, records `APPROVED_BY_HUMAN` |
  | `make agent-replay JOB_ID=…` | Run the graph for a job_id without Pub/Sub (rebuilds the event from the audit tables), for testing and re-investigation |
  | `make agent-brain-sync` | Refresh `brain/schemas` from `infra/bq` and run the brain consistency checks |
  | `make agent-test` | Unit and scenario tests (no GCP, fake LLM) |

## 13. Testing strategy
- **Unit tests:**
  - **Policy engine:** a full allow/deny matrix, including plans that try to delete, overwrite, use paths outside landing, or carry unknown action types. Every one must be blocked.
  - **Event parser:** against real `make errors` samples.
  - **Tools:** with faked clients.
- **Scenario tests:** the whole graph runs with a scripted fake LLM.
  - Quota failure leads to an auto retry.
  - A `header` REJECTED event leads to a report with `PROPOSE_DATA_FIX` and no execution.
  - A Python traceback leads to `PROPOSE_CODE_CHANGE`, then the code review, then the report.
  - A low-confidence event leads to `ESCALATE`.
  - A third retry is refused by the policy.
- **End-to-end (you run these):**
  - Upload `mockdata/user_20261016.csv`. You should get a REJECTED event, a report in `actions/<job_id>/` and a BigQuery row.
  - Replay the earlier `QUOTA_EXCEEDED` job with `make agent-replay`. The agent should copy the file back to `landing/`, which starts a new, successful job.

## 14. Delivery phases
| Phase | Content | Exit criteria |
|---|---|---|
| 0 | Brain: `system.md`, runbooks, playbooks, policies (for your review) | You approve the brain content |
| 1 | `incident_core` skeleton: state, LLM factory, policy engine and tests; Terraform SA + table | `make agent-test` passes the policy matrix |
| 2 | Domain pack tools (audit + gcp) + `agent-replay`, gatherers only; evidence written to `evidence.json` | Replay of a real job produces sensible evidence |
| 3 | Investigator, action planner, reviewers, report writer (MD + PDF) | Replay produces a complete report for REJECTED and FAILED cases |
| 4 | Executor (`RETRY_FILE`) + `make agent-approve` + Pub/Sub listener + `agent_incidents` records | End-to-end tests in section 13 pass |
| Later | Switch reasoning roles to Claude + enable patch generation; Cloud Run deployment; notifications (email/Slack) | — |

## 15. Decisions log / open questions
| # | Question | Answer |
|---|---|---|
| 1 | Rename `brian/` → `brain/` | **Yes** (run `mv df-agent/brian df-agent/brain`) |
| 2 | Ollama model | **Use the installed `llama3.2` (3B) for all roles** (limited RAM). Switch to the Claude API once the agent works end to end; it's a config change only. Because a 3B model is weak at reasoning, the design adds **deterministic signature rules** (§16) so known errors are classified correctly even if the LLM struggles. |
| 3 | `make agent-approve` in v1? | **Yes, in v1.** The agent may execute **simple, non-code actions** (v1: `RETRY_FILE`): automatically when the auto rules pass, otherwise after you approve with `make agent-approve`. Code, config and data changes are never executed; they're report-only. |
| 4 | Severity | **Yes, simple rule for now:** `FAILED` = **SEV2** (pipeline/platform problem, may affect other files); `REJECTED` = **SEV3** (one bad file, data owner must fix); raised one level if the same contract fails 3+ times in 24 h. |

**What `make agent-approve INCIDENT=<id>` would do.** When the policy engine says "needs human" for an action the agent *could* execute itself, the agent only writes it into the report. The main case is a `RETRY_FILE` that failed an auto rule: a 3rd retry, confidence below 0.7, or a FAILED job not clearly transient. `agent-approve` would:
1. show the pending actions from `actions/<id>/review.md`;
2. let you confirm each one;
3. execute them through the same executor (still create-only copies, still under the `dfa-agent` SA);
4. append an `APPROVED_BY_HUMAN` row (with your user) to `agent_incidents`.

It **doesn't** apply code patches or data fixes; those always stay manual.

## 16. Running on a small local model (llama3.2, 3B)
A 3B model can summarise and fill simple typed fields, but it isn't reliable at multi-step reasoning or code. So for v1:
1. **Signature rules first.** `brain/signatures.yaml` maps known evidence patterns to a root-cause category with a fixed confidence. Examples: `QUOTA_EXCEEDED|RESOURCE_EXHAUSTED|IN_USE_ADDRESSES` → `TRANSIENT_INFRA` (0.9); event status `REJECTED` + failed check `header|trailer|delimiter|data_type|file_name|contract_match` → `DATA_QUALITY` (0.95); `Traceback` in Dataflow errors → `CODE_BUG` (0.6). The investigator receives the rule match as a **hint**. If the LLM output is invalid, or it contradicts a high-confidence rule without evidence, the **rule wins** and the report flags it.
   **Signal vs context (important).** Signatures only match **failure-signal** text: the event's own error text,
   plus evidence from tools marked `signal=True` (`get_job`, `get_validation_results`, `get_dataflow_errors`,
   `get_logs`, `get_workflow_execution`). Context evidence (`get_quota`, `get_dataflow_job`, `get_gcs_object`, file and
   agent history, other jobs) is shown to the LLM but **never** triggers a signature. Signature patterns must describe
   an *error* (`QUOTA_EXCEEDED`, `Quota … exceeded`), never just name a resource. *(Bug fixed 2026-10-18: the bare
   pattern `IN_USE_ADDRESSES` matched the agent's own quota reading, so every FAILED job was classified QUOTA_EXCEEDED,
   and that misclassification then overrode the LLM.)* The investigator also extracts the **key error lines** (e.g.
   `UnicodeDecodeError: …`) from signal text, puts them first in its prompt, and lists them in the report with their
   evidence id.
2. **LLM where it adds value:** evidence summaries, the human-readable root-cause narrative, and filling the report. Gatherers mostly run a fixed default set of tools; the LLM only adds optional extra lookups.
3. **Structured-output guard:** each LLM call gets one retry with the validation error. If it still fails, the node falls back to the deterministic result and marks the incident `low_llm_confidence`. A `CODE_BUG` with no usable patch becomes `ESCALATE`.
4. **Code patches:** with the 3B model the planner only *describes* the code change (file, function, what to change). Full diffs are generated only when the `action_planner` / `code_reviewer` roles are switched to Claude. Config gate: `features.generate_patches: false` by default.
5. **Small prompts:** only the matching runbook(s) and a trimmed evidence summary go into each prompt, never the whole brain.

Switching to Claude later: set `ANTHROPIC_API_KEY`, change `provider: anthropic` in `config.yaml`, and set `features.generate_patches: true`. Nothing else changes.

## 17. Running it (v1)
```bash
make gcs-setup              # creates the dfa-agent SA, its IAM, file_audit.agent_incidents; lets your gcloud user impersonate it
make agent-venv             # .venv-agent (Google ADK, Google clients, reportlab, …)
make agent-test             # policy matrix, signatures, brain coverage, graph scenarios (no GCP, no LLM)
make agent-brain-sync       # copy BQ schemas into brain/schemas + brain consistency check
ollama serve                # in another terminal, if Ollama isn't already running (model: llama3.2)
make agent-replay JOB_ID=<a FAILED or REJECTED job_id>   # investigate an existing job without Pub/Sub
make agent-listen           # handle new error events as they arrive (Ctrl-C to stop)
make agent-approve INCIDENT=<job_id>                     # approve pending retries for an incident
make agent-graph            # draw the agent workflow → df-agent/graph.mmd (PNG=1 also renders graph.png locally with mermaid-cli, needs Node.js)
```
`agent-graph` builds the real workflow with the configured domain pack (GCP clients are lazy, so no GCP calls) and `workflow.to_mermaid()` draws its real nodes, edges and route names. View `graph.mmd` in VS Code's Mermaid preview or paste it into https://mermaid.live.
Outputs: `df-agent/actions/<job_id>/` (`report.pdf`, `report.md`, `evidence.json`, `review.md`, `state.json`, `proposed.patch` when patches are enabled), plus one row per run in `file_audit.agent_incidents`. `actions/` and `.state/` are git-ignored.

**Code map:**
| Path | What |
|---|---|
| `incident_core/workflow.py` | ADK workflow: intake, gatherers, investigator, planner, code review, action review, executor, report, record |
| `incident_core/agents/` | gatherer (generic tool-loop agent), investigator, planner, reviewers |
| `incident_core/policy.py` | deterministic policy engine (`brain/policies.yaml`) |
| `incident_core/signatures.py` | rule-based root-cause hints (`brain/signatures.yaml`) |
| `incident_core/report/` | Jinja Markdown template + reportlab PDF |
| `incident_core/runner.py` | CLI: `listen`, `once`, `replay`, `approve`, `brain-check`, `graph` |
| `domains/dataflow_ingest/` | event parsing, audit + GCP tools, `RETRY_FILE` executor, report sections |
| `infra/agent.tf` | `dfa-agent` SA + least-privilege IAM + `agent_incidents` table |

## 18. Not-an-incident handling and the investigation trace
**Not an incident.** Intake first asks the domain pack `incident_check(event)`. A job that is `SUCCESS`, still `IN_PROGRESS`, or `DUPLICATE_SKIPPED` is closed immediately as **`NO_INCIDENT`**: no gatherers and no LLM calls. The report says "Not an incident: no action required", with the facts (rows loaded, validation, recon, archive path), and the run is recorded with `status = NO_INCIDENT`. This mostly applies to `agent-replay`, since successful jobs never reach the error topic.

**Investigation trace.** Every step is logged to the console and saved per incident:
```
19:42:25 INFO  ====================================================================================
19:42:25 INFO  INCIDENT f47c2e49-… | REJECTED user_load user_20261016.csv | trace: …/trace.jsonl
19:42:25 INFO  [f47c2e49] intake           ▶ intake started
19:42:25 INFO  [f47c2e49] intake           incident confirmed, severity SEV3; starting investigation
19:42:26 INFO  [f47c2e49] audit_agent      get_job(job_id=f47c…) [default] → audit-1: job …: status=REJECTED … (0.8s)
19:42:35 INFO  [f47c2e49] audit_agent      LLM #1 choose_tools [llama3.2] attempt 1: ok (9.1s)
19:42:41 INFO  [f47c2e49] investigator     signatures matched: rejected_header→DATA_QUALITY (0.95)
19:42:55 WARN  [f47c2e49] investigator     LLM #4 root_cause [llama3.2] attempt 1: INVALID (…) (12.1s)
19:43:05 INFO  [f47c2e49] investigator     root cause DATA_QUALITY (confidence 0.95, via signature)
19:43:30 INFO  [f47c2e49] action_reviewer  policy: PROPOSE_DATA_FIX → REPORT (manual action for a human …)
19:44:51 INFO  RESULT f47c2e49 | status AWAITING_HUMAN | root cause DATA_QUALITY (0.95) | executed nothing | 9 LLM call(s) | 146.0s
```
| Output | Content |
|---|---|
| `actions/<id>/trace.jsonl` | One JSON line per step: timestamp, elapsed, node, kind (start/end/tool/llm/signature/decision/execution/note/error), message, duration, data |
| `actions/<id>/trace.md` | The same as a readable table; also embedded in the report as "Investigation trace" |
| `actions/<id>/llm/NN_<role>_<purpose>.json` | Each LLM call's system prompt, user prompt, output or validation error, model and duration (`logging.save_llm_io`) |

Replaying an incident keeps the previous `trace.jsonl` / `llm/` with a timestamp suffix. `logging.level: DEBUG` in `config.yaml` brings back library logs (httpx etc.).

**Things to check on the first real run:**
- The Ollama server is running and `llama3.2` responds. If the LLM fails, the agent falls back to rules and says so under "Agent notes" in the report.
- Impersonation works: the first GCP call fails with `iam.serviceAccounts.getAccessToken` denied if the token-creator binding hasn't propagated yet (wait a minute).
- `brain/` still has the old top-level copies (`project.md`, `job_metadata.json`, `validation_metadata.json`). The agent doesn't read them; `brain/schemas/` (from `make agent-brain-sync`) replaces them, so you can delete them.

## 19. v2: evidence-first investigation (after the IAM misdiagnosis)
**What went wrong in v1** (incident `ba0fbdb5`: the Dataflow SA had lost `bigquery.dataEditor`):
| # | Failure | v2 fix |
|---|---|---|
| 1 | Tracebacks were cut to their **first** 3,000 chars and evidence to its first 6,000. The real error (`Access Denied … Permission bigquery.tables.create denied … 403`) is at the **bottom** of a traceback and was lost. | Messages are fetched in full. Long strings are clipped **head + tail** (the tail holds the exception), per string rather than per blob. |
| 2 | The key-error regex ran on double-escaped JSON and found only the Beam `Workflow failed` wrapper. | New deterministic **log analyst** node (`incident_core/errors.py`) parses raw texts into an **error digest** (below). |
| 3 | The permission signature didn't match BigQuery wording, and a generic `python_traceback` (0.8) matched every Dataflow failure. | Signatures run on the digest, which is normalised (e.g. `PERMISSION_DENIED http=403 permission=bigquery.tables.create`). The permission, not-found, schema and BigQuery-quota signatures are broadened. A generic traceback is only a weak hint (0.55); CODE_BUG at 0.8 needs a frame from **our** code (`/pipeline/…py`). |
| 4 | The LLM said DATA_QUALITY with 0 failed checks and nothing stopped it. | **Consistency guards** reject impossible answers (below). |
| 5 | Small-model gatherer summaries added ~80 s and no information. | Gatherers are deterministic. The LLM tool loop runs only when the investigator asks for something specific; summaries are off by default. |
| 6 | The planner LLM invented action type `CREATE`. | Output is constrained to the plan's own action types (dynamic `Literal`). **Remediation steps are deterministic templates** filled from the digest (permission, resource, principal). |

**New flow:** `intake → gatherers → log_analyst → investigator ⇄ gatherers → planner → reviewers → executor → report → record`

**Error digest** (log analyst, no LLM). For every error text in this job's signal evidence:
- **Exception chain:** the *last* exception of each traceback, plus `During handling…` / wrapped errors (e.g. `RuntimeError` → `HttpForbiddenError`).
- **Google API error fields:** HTTP code, gRPC status, reason, message (BigQuery/GCS JSON payloads embedded in exception text).
- **Permission and resource:** e.g. `Permission bigquery.tables.create denied on dataset bigquerytarun:raw`.
- **Failing Dataflow step:** from `Workflow failed. Causes: S56:LoadToTargetTable/WriteToBigQuery/...`.
- **Grouping:** duplicates (Dataflow retries a failing bundle 4×) are grouped with a count and first-seen time.
- **Class:** `permission | not_found | quota | transient | encoding | schema | exception`. The **primary error** is the most specific one: an HTTP/permission error beats a bare exception, which beats the framework wrapper.

**Hypothesis verification.** When a signature matches, the domain pack can run read-only checks that **confirm** it. For a permission error, the agent:
- reads the Dataflow job's worker service account (`get_dataflow_job`);
- lists that account's project roles (`get_principal_roles`, Resource Manager IAM policy);
- reads the target dataset's access entries (`get_dataset_access`).

The report can then say *"dfa-dataflow@… has roles [dataflow.worker, bigquery.jobUser, …]; none grants bigquery.tables.create on raw"*. This needs two extra read-only roles on `dfa-agent`: `roles/iam.securityReviewer` (read IAM policies) and `roles/bigquery.metadataViewer` (dataset metadata, no table data).

**Consistency guards** (code, applied to the LLM's answer):
| Rule | Effect |
|---|---|
| `DATA_QUALITY` needs status REJECTED or at least one failed validation check | otherwise the answer is rejected and the signature or UNKNOWN is used |
| A high-confidence signature (≥ 0.85) on the primary error | decides the category; the LLM can only explain it |
| `TRANSIENT_INFRA` without a transient signature | confidence capped at 0.6, so it is **never auto-retried on the model's say-so** |
| No valid evidence id cited | confidence × 0.6 |

**CONFIG incidents** now also plan a `RETRY_FILE`. It needs a human (`make agent-approve`) after the config fix, because policy auto-approves retries only for TRANSIENT_INFRA.

**Evaluation harness (measure, don't guess).** `make agent-eval-add INCIDENT=<id> EXPECTED=<CATEGORY>` saves a real incident's event + evidence to `df-agent/evals/cases/`. `make agent-eval` replays every case through log analyst + investigator with the configured model, then prints accuracy and a confusion table. Use it to compare llama3.2 against Claude and to keep fixes from regressing.

**Pipeline side:** `publish_failure` now keeps the **tail** of each Dataflow error message (the exception), not the head.

## 20. v3: Airflow (Cloud Composer 3) and top-down investigation
The pipeline's orchestrator changed from Cloud Workflows to **Airflow on Composer 3** (`project.md` §§1–3, 15). The agent now
investigates the way an on-call engineer would: **Airflow DAG run → failed task → its log → Dataflow job → failing step
→ error → BigQuery audit row**.

**Event schema v2.** `orchestration` now holds `type: airflow`, `environment`, `dag_id`, `dag_run_id`, `tasks[]` (state, try,
duration), `failed_task` and `task_error` (tail of that task's log). `task_error` is part of the event's failure-signal text.
If the run failed before `register_job` wrote a row, the incident id falls back to the `dag_run_id`. v1 (Workflows) events
still parse, for replays of old incidents.

**Tools** (`domains/dataflow_ingest/tools_gcp.py`). Airflow is read through the Airflow REST API v1 of the Composer environment
(`clients.AirflowApi`: the URL comes from the Composer API; requests carry the impersonated `dfa-agent` token; **only GET is
implemented**). `dfa-agent` has `roles/composer.user`, and Composer registers it in Airflow as **Viewer**
(`webserver-rbac_user_registration_role`), so it cannot trigger, clear or delete runs even if the code tried.

| Tool | Signal? | Notes |
|---|---|---|
| `get_airflow_dag_run(dag_run_id)` | context | state, times, conf |
| `get_airflow_task_instances(dag_run_id)` | context | every task's state/try/duration/queued time; `failed` list |
| `get_airflow_task_log(dag_run_id, task_id, try_number=0)` | **signal** | latest try by default; head + tail kept |
| `find_dataflow_job(audit_job_id)` | context | finds `ingest-<job_id>`, or confirms the launch never created a job |

Removed: `get_workflow_execution` and the `workflow_execution` log preset (the agent SA no longer has `workflows.viewer`).

**Default calls** (FAILED): DAG run → task instances → failed task's log (replays without `failed_task` read `run_dataflow`)
→ `find_dataflow_job` when the event has no Dataflow id → Dataflow job, errors, step logs → GCS object → quotas, active jobs.

**Failing layer** (`pack.failing_layer`, deterministic): `AIRFLOW` (a task other than `run_dataflow`/`finalize` failed, or
`run_dataflow` failed and no Dataflow job exists), `DATAFLOW` (job FAILED/CANCELLED), `PIPELINE` (job DONE but status
FAILED, i.e. reconciliation), `DATA` (REJECTED). It is shown in the report facts and at the end of the new **Investigation
path** table (`report_sections()["path"]`).

**Signatures and runbooks.** New: `dataflow_launch_rejected` (CONFIG 0.88, runbook `DATAFLOW_LAUNCH_FAILED`),
`airflow_zombie` (TRANSIENT_INFRA 0.85), `airflow_task_timeout` (TRANSIENT_INFRA 0.65: below the 0.7 auto-retry bar on
purpose), `airflow_dag_code_error` (CODE_BUG 0.8, a frame in `dags/…py`); runbook `AIRFLOW_TASK_FAILED`. The error digest
also reads the HTTP code from googleapiclient's `<HttpError 400 when requesting …>`.

**Not changed:** retries are still the create-only copy `invalid/` → `landing/` (a new generation means a new DAG run). The
agent never uses Airflow's own clear/trigger.

**Tests:** `tests/test_airflow.py`: v2 parsing, top-down call order, replay of a `composer` job, the new signatures, failing
layer rules, and two graph scenarios (launch rejected → CONFIG at the AIRFLOW layer; Latin-1 crash → CODE_BUG at the
DATAFLOW layer, traced through `run_dataflow`).

## 21. Incident folder layout and the ServiceNow change request (`change.md`)
**Layout.** The incident folder holds only what a person opens. Everything machine-readable or supporting moves to `details/`:
```
actions/<incident_id>/
  report.pdf                 the incident report (for people)
  change.md                  ServiceNow Change Request, ready to copy field by field (or "no change needed" + why)
  details/
    report.md                source of report.pdf
    change_request.json      the same CR as a ServiceNow Table API payload (POST /api/now/table/change_request)
    evidence.json  state.json  review.md  trace.jsonl  trace.md  proposed.patch (if any)
    llm/                     LLM prompts and responses
    history/                 trace.jsonl / llm/ of earlier runs (replays), timestamped
```
`make agent-approve` and `make agent-eval-add` read `details/` (and fall back to the old flat layout for older incidents).

**When a CR is needed.** A change request is drafted when the plan contains a change a human must make to the service:
| Plan contains | CR? | Type |
|---|---|---|
| `PROPOSE_CODE_CHANGE` | yes | **Normal** (Emergency if SEV1) |
| `PROPOSE_CONFIG_CHANGE` (IAM, template, quota, Terraform) | yes | **Normal** (Emergency if SEV1) |
| `RETRY_FILE` waiting for a human only | yes | **Standard** ("re-run ingestion file", pre-approved, create-only copy) |
| `RETRY_FILE` already executed automatically | no | the policy allowed it; it's recorded in the report and `agent_incidents` |
| `PROPOSE_DATA_FIX` only (REJECTED file) | no | the data owner fixes and re-uploads the file; nothing in the service changes |
| `ESCALATE` / `REPORT_ONLY` / not an incident | no | raise a CR after the investigation finds a change |

When no CR is needed, `change.md` says so, with the reason and what to do instead.

**What `change.md` covers** (the standard ServiceNow change form plus what CAB reviewers ask for):
| Section | Content (derived from the incident, never invented) |
|---|---|
| Summary fields | Short description, Type, Category, Service, Configuration item(s), Risk, Impact, Urgency, Priority (ServiceNow impact × urgency matrix), Assignment group, Requested by, Environment, Related incident, State = New |
| Fields you fill | Number, INC number, Assigned to, Planned start/end (with the estimated duration), CAB date |
| Description | What failed, where (failing layer, Airflow run, Dataflow job), impact (file, contract, target table, rows) |
| Justification | Root cause, confidence, how it was determined (signature/verification), evidence ids, what happens without the change |
| Implementation plan | Numbered steps: pre-checks, the fix (the action's own remediation steps, the patch in `details/`), deploy (`make docker` / `make dags-deploy` / `make gcs-setup`), retry the failed file, verify |
| Risk and impact analysis | Risk level and why, blast radius (which contract/files/table), data impact, downtime (none expected), dependencies (Composer up, quota) |
| Test plan | Unit tests to run, Terraform plan review, end-to-end retry, BigQuery verification SQL |
| Backout plan | Per change type: redeploy the previous image / revert the DAG / revert the Terraform change; a retry has no service backout (rows can be removed by `_job_id` by the data owner) |
| Post-implementation verification | SQL on `job_metadata` / `validation_metadata`, the Airflow run to check |
| Communication plan | Who to tell before and after (data owner of the contract, ops) |
| Approvals | Standard: pre-approved model; Normal: change manager + CAB; Emergency: ECAB, with a retrospective review |
| Closure | Close codes and a close-notes template |

**Rules for the drafted values.** Type, risk, impact, urgency and priority are computed from the severity, the action types,
the code-review risk and the confidence (deterministic, `pack.change_request()`). Risk: **High** if the code review says
HIGH or a code change rests on confidence < 0.7; **Moderate** for code changes and IAM changes; **Low** for other config
changes and retries. Organisation values (assignment group, requested by, service name, environment) come from the
`change:` section of `config.yaml`. The CR is a **draft**: the agent never creates records in ServiceNow.

**Code:** `incident_core/report/change.py` + `change.md.j2` (generic rendering and the ServiceNow payload),
`DomainPack.change_request(state)` (pipeline-specific content; default: no CR), `domains/dataflow_ingest/change.py`.
Tests: `tests/test_change.py`.

## 22. v4 report: an actionable runbook per incident (design only, deferred 2026-11-03)
Target: the sample `incident-94ae5219-rca-report.pdf`. The report answers, page by page: *what broke and what do I run
first → why should I trust the diagnosis → which branch am I on → exactly what to do → how to recover and know it
worked → what to change afterwards → where's the proof*. A new layout alone won't get there: incident 94ae5219 was
diagnosed CODE_BUG (0.55, "fix dataflow-job/") although the error was `404 Unable to open template file`. So v4 has
three parts, done in this order.

### 22.1 Diagnosis fixes (evidence and classification)
| # | Fix | Where |
|---|---|---|
| 1 | New signature **`template_unavailable`** (CONFIG 0.92): `Unable to open template file`, `404 … flexTemplates:launch`, `Unable to (find\|read) template`. Replaces `template_missing`. | `signatures.yaml` |
| 2 | New signature **`dataflow_launch_failed`** (CONFIG 0.7, `when: dataflow_state NOT_STARTED`): any `flexTemplates:launch` error. If no job exists, a launch problem outranks the generic traceback (0.55) and loads the launch runbook, never `DATAFLOW_JOB_FAILED`. | `signatures.yaml` |
| 3 | **Playbook checks run automatically.** Each playbook (22.2) lists read-only checks. When its signature matches, the log analyst runs them, like the IAM verification today. Results decide the branch, and they feed confidence. | `log_analyst`, `pack.verification_calls` |
| 4 | **Two layers:** `failed_in` (where it broke: AIRFLOW / DATAFLOW_LAUNCH / DATAFLOW / PIPELINE / DATA) and `reported_by` (e.g. Airflow task `run_dataflow`). | `pack.failing_layer` |
| 5 | **Confidence is explained:** "confirmed by gcp-3 (404) and gcp-8 (template missing)". Unconfirmed claims name the check that would settle them. | `pack.report_model` |
| 6 | **Merge duplicate errors:** the same message in two wrappers counts as one error. The digest groups by kind + normalised message. | `incident_core/errors.py` |
| 7 | **Useful log lines:** skip Airflow's `::group::` / `::endgroup::` and INFO noise. Quote the first ERROR line and its context, not the last line. | `tools_gcp._key_lines` |
| 8 | **Code review only when code is proposed.** No "INSUFFICIENT" section otherwise. | report |
| 9 | **LLM health check at start-up** (`listen`/`once`/`replay`): a failed Ollama ping is logged loudly once. The report gets one "Agent health" panel instead of 8 failed-call notes. | `runner`, report |
| 10 | **Pipeline side:** `finalize` reads the failed task's log with Airflow's own log reader (Composer 3 doesn't keep it at the bucket path), so the event's `task_error` is filled. A new last task `fail_if_ingestion_failed` marks the run failed, so `finalize` itself no longer fails by design. | `dags/` |

**New read-only tools** (all GET/list; IAM unchanged except where noted):
| Tool | Settles |
|---|---|
| `list_gcs_prefix(uri)` | similar files / wrong folder (pipeline buckets only) |
| `get_bucket_config(bucket)` | lifecycle rules, versioning, soft delete, retention |
| `check_bucket_access(bucket, member)` | whether a pipeline SA can read objects (bucket + project IAM, via `iam.securityReviewer`, already granted) |
| `get_rendered_task_config(dag_run_id, task_id)` | the template path, image, SA and parameters the run **actually** used (Airflow `rendered_fields`) |
| `get_airflow_task_log` for **every** failed task | e.g. why `finalize` failed (context, not signal, unless it's the first failure) |
| `get_recent_changes(hours)` | Admin Activity audit logs before the failure: IAM policy changes, bucket/object deletes, Composer/DAG updates, image pushes |
| `get_data_contract(contract)` | target table, load mode, columns (`dataflow-job/contracts/*.yaml`) + owner/consumers from `config.yaml` |
| `get_dag_failures(hours)` | other ingestion runs failing the same way (blast radius) |

### 22.2 Fix playbooks (`brain/playbooks/<signature>.yaml`)
Structured, reviewable, one per known failure (fallback: one per category). Commands and facts come from templates and
evidence. An LLM may phrase summaries, but it never writes commands.
```yaml
id: template_unavailable
headline: "Dataflow couldn't open its template file, so {job_name} never started."
explain: "A Flex Template launch starts by reading a JSON spec in GCS that points to the container image. ..."
do_first: {text: "Check whether the template exists. The result decides the fix.", check: template_exists}
checks:                       # run automatically (22.1 #3); shown with their result
  template_exists: {tool: get_gcs_object, args: {path: "{template_path}"}}
  template_folder: {tool: list_gcs_prefix, args: {uri: "{template_dir}"}}
  bucket_config:   {tool: get_bucket_config, args: {bucket: "{dataflow_bucket}"}}
  rendered:        {tool: get_rendered_task_config, args: {dag_run_id: "{dag_run_id}", task_id: run_dataflow}}
branches:                     # "Find the cause"; the branch whose `when` matches the check results is highlighted
  - {id: missing, when: {template_exists.exists: false, template_folder.similar: false}, title: "Not found, no similar file", fix: A}
  - {id: access,  when: {template_exists.exists: true}, title: "File exists: the pipeline SA may not be able to read it", fix: B}
  - {id: path,    when: {template_exists.exists: false, template_folder.similar: true}, title: "A similar file exists: wrong path", fix: C}
fixes:                        # steps with commands; unknown values stay as amber <PLACEHOLDER>, never guessed
  A: {title: "Restore or rebuild the template", steps: [...]}
  B: {...}
  C: {...}
reprocess: {...}              # duplicate risk from rows_loaded, steps, done_when, if_fails_again
follow_ups: [...]             # "Stop it recurring"
```
First set: `template_unavailable`, `dataflow_launch_failed`, `permission_denied`, `quota_exceeded`, `encoding_error`,
`bq_schema_mismatch`, `bq_not_found`, `airflow_zombie`, `airflow_task_timeout`, `airflow_dag_code_error`,
`recon_mismatch`, `rejected` (one for all data-quality checks, with check-specific text), and `unknown`.

### 22.3 Report v4 (HTML → PDF)
- **One data object:** `pack.report_model(state)` → `details/incident.json` (facts, timeline, claims with evidence ids,
  branches with check results, filled fix steps, follow-ups, agent health). Everything is rendered from it. The same
  JSON can later feed Slack or a web view.
- **Rendering:** Jinja HTML + CSS → PDF with **headless Chromium (Playwright)**. Landscape 1280×800 px pages, a sidebar
  with real internal links on every page, Archivo / Source Sans 3 / IBM Plex Mono (OFL; downloaded once by
  `make agent-fonts`, system fallbacks otherwise). Status colours are the same on every page: green confirmed, red
  failed, amber unverified or needs input, grey not reached. Commands are hard-wrapped with `\` and kept in one block.
- **Pages (only the relevant ones are rendered):**
  1. **Now:** plain-language headline (never an error code first), failure map with the point where it stopped, "Do this first", impact, how sure we are.
  2. **Why it failed:** the error block, what it means, diagnosis corrections (e.g. classifier vs evidence), Confirmed / Ruled out / Still unknown with evidence ids.
  3. **Find the cause:** the playbook's branches, with check results and the matching branch highlighted.
  4. **Fix pages:** one per remaining branch (merged when only one is left).
  5. **Reprocess and confirm:** duplicate risk, steps, "Done when" checklist, "If it fails again".
  6. **Stop it recurring:** follow-ups table, plus the agent health panel kept separate from the production issue.
  7. **Incident record:** timeline, evidence index, identifiers, links. No full trace (that stays in `details/trace.md`).
- `details/report.md` keeps the full Markdown version (trace, every evidence item) for audit and diffs. `change.md`
  (§21) uses the same model (fix steps → implementation plan).
- **Fallback:** if Chromium isn't installed, the PDF is rendered from `report.md` as today and the run logs a warning.
  Tests check `incident.json` and the HTML; they never need a browser.

## 23. Moved to the Sherlock repo (2026-11-17)
The agent was split out of the pipeline repo so the two can evolve independently.

| | `dataflow-agent` (pipeline) | `Intelligent-Incident-Manager/Sherlock` (agent) |
|---|---|---|
| Contents | `infra/`, `dags/`, `dataflow-job/`, `mockdata/`, `scripts/` | `incident_core/`, `domains/`, `knowledge/` (was `brain/`), `evals/`, `tests/`, `config.yaml`, this doc |
| GCP resources | Creates **all** of them, including `infra/agent.tf` (SA `dfa-agent`, IAM, `file_audit.agent_incidents`) and the `agent_operator` impersonation grant | Creates **none**; only reads/uses them |
| Make targets | pipeline, Airflow and infra targets | the same `agent-*` targets as before, in the repo-root Makefile (one Makefile for the whole IIM repo) |

What changed in the agent:
- **Configuration:** the `DFA_*` values used to come from the pipeline's Terraform outputs. They now come from
  `Sherlock/.env` (copy `.env.example`; the values are the pipeline's `terraform -chdir=infra output`). The agent
  loads that file at startup (`config.load_env`; shell variables win); `config.yaml` is unchanged. Targets that talk to
  GCP fail fast without it (`make agent-env-check`).
- **Pipeline code access via `.env`:** `DataflowIngestPack.repo_root()` no longer assumes the parent folder. It returns
  `DFA_PIPELINE_REPO` (config `pipeline_repo`; relative to `Sherlock/` or absolute) when that folder exists, else
  `None`. With it set, the planner's `read_repo_file` / `list_repo` (confined to that folder, no venvs, state or
  secret-looking files) and the code reviewer's `git apply --check` work as before. Patch drafting still also needs
  `features.generate_patches: true` (off by default). Without it, code fixes stay as described steps in the report
  and `change.md`.
- **Schemas:** `knowledge/schemas/*.json` are now maintained here by hand. `make agent-knowledge-check` (was
  `agent-brain-sync`) no longer copies them from `infra/bq/`; it only runs the consistency check. When the pipeline's BQ schemas change, copy the files over.
- **Runtime data:** `actions/` and `.state/` were not moved (they stay in `dataflow-agent/df-agent/`). Sherlock starts
  with empty ones. Run `make agent-venv` to create `Sherlock/.venv-agent`.

## 24. `brain/` renamed to `knowledge/` (2026-11-17)
The name now says what the folder holds: the domain knowledge the agent reads (system overview, glossary, signatures,
playbooks, policies, runbooks, BQ schemas). Earlier sections keep the old names as history.

| Before | After |
|---|---|
| `brain/` | `knowledge/` |
| `incident_core/brain.py`, class `Brain` | `incident_core/knowledge.py`, class `Knowledge` |
| `config.yaml` `brain_dir: brain` | `knowledge_dir: knowledge` |
| `python -m incident_core.runner brain-check` | `... knowledge-check` |
| `make agent-brain-sync` | `make agent-knowledge-check` (it only checks; nothing is synced since §23) |
| `tests/test_signatures_and_brain.py` | `tests/test_signatures_and_knowledge.py` |

## 25. Real code-change proposals (2026-11-17)
For a `PROPOSE_CODE_CHANGE` the agent now recommends the **actual code edit**, not just a description. It never
writes to the pipeline repo: the change is shown in the IIM UI (diff, review, download) and recorded; a person applies
it and raises the PR.

How it works (`incident_core/agents/coder.py`, on when `features.generate_patches: true` and `DFA_PIPELINE_REPO` is set):
1. **Pick the files deterministically** (≤ 4): traceback frames that match a repo file by path suffix, file paths named
   in the runbook/action text, and files containing the symbols the runbook names in backticks (e.g. `ReadFromText`,
   `ParseRecord` for ENCODING_ERROR). Tests, venvs, state and secret-looking files are never read.
2. **Ask the model for edits, not a diff** (role `code_writer`, falls back to the default model): a short explanation
   plus `{path, find, replace}` edits where `find` is copied verbatim from the file. A new file (e.g. a unit test) has
   an empty `find`.
3. **Validate against the real code**: the path is inside the repo and not infrastructure (Terraform) or secrets;
   `find` occurs exactly once (trailing-whitespace-tolerant); Python files still parse. Rejected edits go back to the
   model once with the reasons.
4. **Build the diff itself** (difflib, git format, `a/` `b/` paths relative to the repo root) → `details/proposed.patch`;
   the code reviewer then runs `git apply --check` on it and gives a verdict and risk.

Database (migration `002_code_changes.sql`): `actions.patch`, `patch_explanation`, `patch_files`, `review`.
UI: Actions tab shows the diff, the files, the review and `git apply` result, Copy / Download `.patch`, and
**Accept / Reject proposal** (recorded in `approvals` with the typed name; nothing is executed). The incident page title
is the job id.
Model quality matters: llama3.2 often can't produce valid edits (the proposal is then left as a description, with the
reason in the trace); point `llm.roles.code_writer` at Claude for reliable patches.

## 26. Migration from LangGraph to Google ADK (implemented 2026-12-30, not yet run)

**Goal:** every agent, LLM call, tool call and the workflow itself run on Google ADK. LangGraph and LangChain are removed
completely. What the agent decides, records and shows in the UI stays the same.

**Version:** `google-adk` 2.x (2.17.1 is current; needs Python 3.11+, we use 3.12). We build on its graph `Workflow`.
`SequentialAgent`, `ParallelAgent` and `LoopAgent` are deprecated in 2.x, so they are not used.

### 26.1 Mapping
| Today (LangGraph / LangChain) | ADK |
|---|---|
| `StateGraph` in `graph.py` | `Workflow(name="sherlock", edges=[...])` in `workflow.py` |
| Conditional edges | Nodes return `Event(route=...)`; the edges map each route to a node |
| Parallel gatherers + fan-in edge | Fan-out edges + `JoinNode` |
| Investigator → gatherers loop | Routed cycle, same `evidence_rounds` limit |
| `IncidentState`, with `operator.add` for evidence and notes | ADK session state. ADK has no reducers, so gatherers return their evidence as node output and one step after the join appends it, in fixed order (evidence ids stay stable) |
| LLM roles through `init_chat_model` + `with_structured_output` | One `LlmAgent` per role with `output_schema`, run from its node with `ctx.run_node()` |
| `bind_tools` loop in the gatherers | `LlmAgent` with ADK tools built from each `ToolSpec` |
| Tool budget in the loop | `before_tool_callback` counts calls; `before_model_callback` ends the run once the budget is used. The duplicate check and evidence recording stay in the gatherer |
| LLM tracing | Still in `structured()`; `before_model_callback` / `after_model_callback` for the tool loop |
| `SqliteSaver` (`checkpoints.sqlite`) | `SqliteSessionService` (`.state/sessions.sqlite`), one session per run |
| `graph.invoke()` | ADK `Runner`; `run_incident()` stays synchronous for the CLI |
| `get_graph().draw_mermaid()` | Mermaid text generated from the workflow's own edge list |

### 26.2 What is an LLM agent and what is code
| Node | Type |
|---|---|
| `audit_agent`, `gcp_agent` | Default lookups in code, then an `LlmAgent` with tools for extra lookups |
| `investigator`, `action_planner` (+ `code_writer`), `code_reviewer`, `action_reviewer` | Code node that prepares the facts, runs its `LlmAgent`, then applies the guards |
| `intake`, `log_analyst`, `executor`, `report_writer`, `record`, `close_no_incident` | Code only (ADK function nodes) |

The rules that keep a small model honest do not move into prompts: signatures, live verification, consistency guards, the
policy engine and edit validation stay in code. An LLM still cannot approve an action, only downgrade it.

### 26.3 Models
`config.yaml` keeps `provider` per role: `ollama` (through ADK's `LiteLlm`, `ollama_chat/<model>`), `anthropic` (ADK's
`AnthropicLlm`) and `none` (rules only). New: `gemini`. An invalid structured answer is retried once with the validation
error, then falls back to the deterministic result, as today.

### 26.4 Unchanged
`knowledge/`, `domains/`, policy, signatures, error digest, reports, artifacts, Postgres store, `agent_events`, the API, the
UI, and every CLI command and make target. Node names stay the same, because the live monitor draws them by name.
Approvals stay on the Postgres + CLI path rather than ADK's human-input pause: a decision can come days later, and the
policy is re-checked with fresh facts at that moment.

### 26.5 Evals
The recorded cases stay as they are. `agent-eval` runs them through the ADK log analyst and investigator and scores the
root-cause category. ADK's own evaluators score response text and tool trajectories, which is not what we measure.

### 26.6 Files
| File | Change |
|---|---|
| `incident_core/graph.py` | Renamed to `workflow.py` (steps, edges, sessions, diagram) |
| `incident_core/llm.py` | Rewritten: model factory, structured answers, tool-calling agent, `ToolSpec` → ADK tool |
| `incident_core/adk.py` | New: step function → traced workflow node, state merging, running a workflow |
| `incident_core/agents/*.py` | Nodes become async and call `LlmAgent`s; the decision logic is untouched |
| `incident_core/state.py` | Removed: the state is the ADK session state |
| `incident_core/runner.py`, `evals.py` | Adapted to ADK sessions and the ADK runner |
| `requirements.txt` | Remove `langgraph*`, `langchain*`; add `google-adk`, `litellm`, `anthropic` |
| `tests/` | Same scenarios and assertions through the ADK runner, plus a scripted fake model for the tool loop and invalid-output retry |
| `README.md`, `project.md`, `config.yaml` | Wording, model examples |

### 26.7 Risks
- **Blocking calls:** ADK runs plain functions on its event loop, and our GCP clients block. Nodes run them in threads;
  otherwise the "parallel" gatherers would run one after the other.
- **llama3.2 tool calling:** ADK's docs warn that this model tends to loop on tool calls. The existing budget
  (`gatherer_extra_tool_calls`) becomes a hard stop in the callback.
- **One event loop per process:** model clients keep connections tied to their event loop, so `adk.py` reuses one loop for
  every incident instead of starting a new one each time.
- **`litellm` version:** ADK supports only versions below 1.106.3, so `requirements.txt` pins it. Raise it together with ADK.
- **Old checkpoints:** `checkpoints.sqlite` is not converted. Incident history is in Postgres and is unaffected.

### 26.8 Done when
1. `make agent-test` passes with the scenario assertions unchanged.
2. `make agent-eval` still gives CONFIG for case ba0fbdb5.
3. `make agent-replay` on a past incident gives the same category and actions, and shows in the live monitor.
4. No `langgraph` or `langchain` left in code or requirements.

## 27. LLM guardrails for sensitive data (2026-12-30, implemented, not yet run)

### 27.1 Goal and decisions
The pipeline carries banking customer data, and people sometimes log database passwords. Rules:
1. No customer data, password or other secret is sent to an LLM.
2. Every LLM call is checked before it is sent and after it answers, and leaves an audit record.
3. The investigation stays accurate: only the log entry that holds sensitive data is withheld, never the whole log.

| Question | Decision |
|---|---|
| Review of LLM calls | Automatic, with a full audit |
| Withheld log entry | Replaced by a structural stub |
| Presidio (names in free text) | Not used |
| Hosted models (Claude, Gemini) | Allowed. The guard applies to them the same way; the audit shows local or hosted |
| Stored files and database | Not cleaned: evidence, reports and the UI keep the original values |

### 27.2 Where data could reach an LLM before this
| Path | Finding |
|---|---|
| `get_validation_results` | Failed checks carry **sample customer rows** (`details.samples`). Evidence of incident 1a6ba5b3 has 5 email addresses in `audit-2`. |
| Gatherer tool loop | The model got up to 2,000 characters of **raw tool output**, including those rows, when the investigator asked for more. |
| Error digest, summaries, root cause | Built from exception text, which can quote a value or a connection string. Used by five agents. |
| Retry prompt | Repeats the validation error, which can quote the previous answer. |
| Repo files | The code writer sends up to 4 source files; files were skipped by name, not by content. |

### 27.3 Flow
```
 evidence (raw) ──▶ prompt text ──▶ [1 Withhold entry] ──▶ [2 Input gate] ──▶ LLM ──▶ [3 Output gate] ──▶ step
      │                                                          │                          │
      └──▶ log analyst (rules, no LLM): reads the raw text       └── every call ──▶ [4 Audit: llm_calls]
```

### 27.4 Layer 1: withhold the sensitive entry (`incident_core/guard.py`)
Runs whenever evidence, the event, the digest or the root cause is turned into prompt text. The unit is one log entry, one
timestamped record inside an Airflow task log (a traceback belongs to its record), or one field of an audit row. The stub:
```
[withheld: PASSWORD | 2026-11-17T16:02:52 | ERROR | exception: OperationalError | at: pipeline/db.py:88 in connect | says: authentication failed]
```
Often the failing log is the one with the sensitive value, so dropping it silently would hide the cause. The stub's fields
come from fixed patterns and a fixed list of error phrases, never from free text. The log analyst uses rules, not an LLM,
so signatures, digest and live verification still use the full entry.

### 27.5 What is detected
| Type | Examples |
|---|---|
| `PASSWORD` | `password=`, `DB_PASS:`, `PGPASSWORD=`, `"db_password": "…"`, `--password x`, `mysql -p…`, `IDENTIFIED BY '…'`, `user:pass@host` in any URL (also JDBC and Oracle) |
| `SECRET` | API keys, client secrets, bearer/basic headers, JWTs, private keys, Google/AWS/GitHub/Slack/Anthropic key formats |
| `EMAIL`, `PHONE`, `CARD`, `IBAN`, `UK_NI_NUMBER`, `US_SSN`, `BANK_ACCOUNT` | cards use the Luhn check, IBANs mod 97 |
| `CUSTOMER_FIELD` | a value next to a column in `guardrails.sensitive_columns` (`first_name`, `email`, …) |
| `CUSTOMER_ROW` | a raw CSV row, or any field in `guardrails.always_withhold` (`samples`, …) |
| `PROMPT_INJECTION` | "ignore previous instructions" and similar inside a log |

Already masked values (`***`, `<redacted>`, `${DB_PASSWORD}`), service accounts and incident ids are not findings. Source
code is scanned for literal secrets only (`password=settings.password` is fine). `custom_patterns` in `config.yaml` adds
your own, e.g. an internal customer number format.

### 27.6 Layer 2: input gate (`GuardedModel`)
Every agent gets its model through `llm._agent()`, which wraps it. The wrapper sees the final request, including retries and
tool results: it scans every line again, replaces a line that still has a finding, and blocks the call if anything remains.
It also limits calls per incident, prompt size and time. **It fails closed:** if the check itself errors, nothing is sent
and the step uses its rules-only result.

### 27.7 Layer 3: output gate
- An answer with sensitive data or a secret is rejected and retried once, then the rules-only result is used.
- Steps with destructive commands (`DROP TABLE`, `gsutil rm`, `terraform destroy`, granting Owner) are removed.
- Resources named in the answer but not in the prompt are noted in the trace (possible invention).
- Tool calls chosen by the model may only use ids that appear in this incident's event or evidence.
- The action reviewer no longer gets the code patch; the code reviewer does.

### 27.8 Layer 4: audit and UI
Table `llm_calls` (migration 003), one row per attempt, also in `details/llm_calls.jsonl`: role, purpose, model, local or
hosted, verdict (`ALLOWED`, `WITHHELD`, `BLOCKED`, `OUTPUT_REJECTED`, `FAILED`), finding types and counts, the prompt as
sent, and the answer. A blocked prompt or rejected answer is not stored. Incident page: **Guardrails** tab. Live monitor: a
shield with the number of withheld entries on each step.

### 27.9 Done when
1. `make agent-test` passes: planted passwords, emails, cards and rows never reach the fake model.
2. `make agent-eval` gives the same root causes as before.
3. A replay shows its calls in the Guardrails tab.

### 27.10 Limits
Detection cannot promise zero. A bare name or an address in free text, or a password written with no label ("I used
hunter2"), is not recognised. With a hosted model, whatever slips through leaves the company, so a local model is still the
safest choice for real customer data. Stored evidence keeps raw values, and the IIM API has no login.
