# Intelligent Incident Manager (IIM): UI, API and database

> Status: **implemented 2026-11-17 (database, agent changes, API, UI incl. the live monitor); not yet run end to end.**

## 1. Goal
A web UI where people can see every incident an agent handled, read its RCA report and change request, and approve or
reject the actions that need a human. No login for now.

Screens:
```
IIM dashboard  ──▶  application (e.g. Demo-Agent)  ──▶  incident list  ──▶  one incident
 (one card per        incident manager                                     report · change request ·
  application)                                                             actions & approvals · evidence · trace
```
Plus a **live agent monitor** per application: when an incident arrives, an animated architecture flow shows the agent
working through it in real time (incident picked up → audit and GCP agents gathering logs and evidence → log analyst →
investigator → action planner → reviewers → executor → report → recorded), with a live activity feed beside it.

Each application runs its own Sherlock agent. The pattern is the same for every application; only the agent's
configuration (and later its knowledge) differs. Today there is one application, **Demo-Agent** (the dataflow-agent
ingestion pipeline).

## 2. Decisions
| Topic | Decision |
|---|---|
| Layout | IIM root: `Sherlock/` (agent), `backend/` (API), `database/` (schema + migrations), `iim-frontend/` (UI). **One Makefile at the repo root** for every part (targets prefixed `agent-`, `db-`, `api`, `web`); each part keeps its own `.env`, which it loads itself at startup. |
| Stack | React + Vite + TypeScript UI; FastAPI (Python 3.12) API; PostgreSQL 17 (already running locally). |
| Database | New database `iim` on the local server, owner `tarun` (superuser). Credentials only in gitignored `.env` files; `.env.example` files contain placeholders, never the password. |
| Incident index | Postgres **replaces** BigQuery `agent_incidents`, including the retry counting the policy uses. The BigQuery table stays in the pipeline repo, unused. |
| Report files | Stay files, written to `ACTIONS_PATH` (`.env`): a local folder (default `actions`) **or** `gs://bucket/prefix`. With GCS the pod keeps nothing: files are written to a temp folder, uploaded, then deleted. The DB stores each incident's artifact location. The user brings the bucket and grants the agent's identity `roles/storage.objectUser` on it. |
| Applications | The agent registers itself: `APP_ID=demo-agent`, `APP_NAME=Demo-Agent` in Sherlock's `.env`; it upserts its application row on start. |
| Approval | The UI executes immediately: the user types their name, the API runs Sherlock's approval (policy re-check, then execute), and records who did it. Reject is recorded too. |
| Old incidents | Not imported; the DB starts empty. |
| Agent framework | **Google ADK 2.x** (replaced LangGraph on 2026-12-30, with no change to the API, database or UI). Design: `Sherlock/df-agent.md` §26. |
| Live monitoring | Every trace event the agent already produces (node, kind, message, duration) is also written to Postgres `agent_events` and announced with `NOTIFY`. The API streams them to the browser with Server-Sent Events (`LISTEN`, no polling). The agent also reports a heartbeat and what it's doing (idle / investigating `<incident>`). |

## 3. Architecture
```
 Sherlock agent (per application)                         backend (FastAPI)                 iim-frontend (React)
 ─────────────────────────────────                        ─────────────────                 ────────────────────
 investigate ─▶ report files ─▶ ACTIONS_PATH (local|gs://) ◀── read files ──┐
            └─▶ Postgres iim (applications, incidents,     ◀── read index ──┤  /api/...  ◀──▶  dashboard, lists,
                runs, actions, approvals)                                   │                  incident detail
 approve (CLI or API) ◀── subprocess: runner approve ───────────────────────┘                  approve / reject
```
- **The API never executes GCP actions itself.** It calls Sherlock's own CLI for approvals, so policy checks, the
  executor and the agent's credentials stay in one place, and the API's venv stays small (no Google ADK or GCP SDKs
  except `google-cloud-storage` for reading `gs://` reports).
- **Known limitation:** approvals run Sherlock on the API's machine (`SHERLOCK_DIR`). When applications' agents run
  elsewhere (pods), the next step is "approval requested" rows in Postgres that each agent executes. The schema
  already supports it (`approvals.status`).

## 4. Database (`database/`)
```
database/
  .env.example             PGHOST, PGPORT, PGUSER, PGPASSWORD, IIM_DB
  migrations/001_init.sql  schema below (plain SQL, numbered)
  migrate.py               applies new migrations in order, tracked in schema_migrations
```
Tables:

| Table | One row per | Key columns |
|---|---|---|
| `applications` | application | `app_id` (pk, e.g. `demo-agent`), `name`, `description`, `created_at`, `last_seen_at` (agent heartbeat on start / each incident) |
| `incidents` | incident (current state) | `incident_id` (pk), `app_id` (fk), `subject`, `title`, `event_status`, `status`, `severity`, `category`, `confidence`, `root_cause` (summary), `artifacts_uri` (folder: local path or `gs://…`), `snapshot` (jsonb: event, root cause, plan, decisions, executed: what `state.json` holds today), `created_at`, `updated_at` |
| `incident_runs` | agent run or approval (append-only, replaces the BigQuery rows) | `id`, `incident_id`, `app_id`, `status`, `category`, `confidence`, `root_cause`, `actions`, `decisions`, `executed_actions` (jsonb), `executed_retry_count`, `llm_models`, `actor`, `created_at` |
| `actions` | planned action of the latest run | `id`, `incident_id`, `seq`, `type`, `params`, `description`, `steps`, `decision` (AUTO_APPROVED / NEEDS_HUMAN / REPORT / REJECTED), `reasons`, `state` (PENDING / EXECUTED / FAILED / REJECTED_BY_HUMAN / BLOCKED / INFO) |
| `agent_events` | trace step (live monitor) | `id` (bigserial), `app_id`, `incident_id`, `ts`, `elapsed_s`, `node`, `kind` (start / end / tool / llm / signature / decision / execution / note / error), `message`, `duration_s`, `data` (jsonb). Insert trigger runs `pg_notify('agent_events', …)`. Kept 30 days. |
| `agent_status` | running agent (one row per app) | `app_id` (pk), `state` (IDLE / INVESTIGATING / STOPPED), `incident_id`, `host`, `pid`, `heartbeat_at` (every ~30 s while listening; "offline" in the UI after 2 min without one) |
| `approvals` | human decision | `id`, `action_id`, `incident_id`, `decision` (APPROVE / REJECT), `actor` (typed name), `comment`, `status` (DONE / FAILED / BLOCKED), `result` (jsonb), `created_at` |

Incident `status` values are the agent's own: `AUTO_RESOLVED`, `AWAITING_HUMAN`, `APPROVED_BY_HUMAN`, `NO_INCIDENT`,
`DUPLICATE`, `ERROR`.

## 5. Agent changes (`Sherlock/`)
| Area | Change |
|---|---|
| `.env` | New: `APP_ID`, `APP_NAME`, `DATABASE_URL` (`postgresql://<user>:…@localhost:5432/iim`), `ACTIONS_PATH` (default `actions`). |
| `incident_core/store.py` | New `PostgresIncidentStore` (record a run, upsert the incident + its actions, `is_handled`, `retries_24h`, register application). `CompositeStore` keeps the local JSONL mirror as the fallback. `BigQueryIncidentStore` and the pack's `incident_store()` are removed; `config.yaml` drops `gcp.incidents_table`. |
| `incident_core/artifacts.py` (new) | Where report files go: local folder, or GCS (write to a temp folder → upload `<prefix>/<incident_id>/…` → delete local). A re-run moves the previous files to `history/` in the same place, as today. GCS uses the agent's identity (`DFA_AGENT_SA` impersonation, else ADC). |
| `report/writer.py`, `graph.py` | Write files via `artifacts`; the record step also stores the snapshot and actions in Postgres. |
| `runner.py approve` | Reads the snapshot from Postgres (not `state.json`, so it works with GCS). New non-interactive flags for the API: `--action <id>` `--decision approve|reject` `--actor "<name>"` `--comment` `--json`. `make agent-approve` keeps its interactive y/N. Each decision is written to `approvals`, the action's `state`, the incident `status`, and an `incident_runs` row. |
| `incident_core/trace.py` | `Tracer.event` also hands each record to an event sink (Postgres `agent_events` when `DATABASE_URL` is set). Writes are best effort on a background thread: a DB problem never slows or fails an investigation. |
| `runner.py listen/once` | Heartbeat + state in `agent_status`: IDLE while waiting, INVESTIGATING with the incident id while working, STOPPED on Ctrl-C. |
| `requirements.txt` | Add `psycopg[binary]>=3.2`. |
| Tests | Store and approval tests use a fake connection; one optional integration test runs only if `IIM_TEST_DATABASE_URL` is set. |

## 6. API (`backend/`)
```
backend/
  .env.example        DATABASE_URL, SHERLOCK_DIR=../Sherlock, CORS_ORIGINS=http://localhost:5173
  app/main.py         FastAPI app, routers
  app/db.py           psycopg pool, plain SQL queries
  app/artifacts.py    read a file from a local folder or gs://
  app/approvals.py    runs Sherlock's `runner approve ... --json` and returns its result
  tests/
```
| Method & path | Returns |
|---|---|
| `GET /api/health` | API + DB status |
| `GET /api/applications` | apps with counts: total, awaiting approval, auto-resolved, errors, last incident, last seen |
| `GET /api/applications/{app_id}/incidents?status=&category=&q=&limit=&offset=` | incident list |
| `GET /api/incidents/{id}` | incident + snapshot (root cause, investigation path, plan) + actions + approvals + runs + `timeline` (see §7b) |
| `GET /api/incidents/{id}/files/{name}` | `report.pdf`, `change.md`, `report.md`, `evidence.json`, `trace.md`, `review.md`, `change_request.json` (streamed from local or GCS) |
| `POST /api/incidents/{id}/actions/{action_id}/approve` `{actor, comment}` | approval result (DONE / FAILED / BLOCKED by policy) |
| `POST /api/incidents/{id}/actions/{action_id}/reject` `{actor, comment}` | recorded rejection |
| `GET /api/applications/{app_id}/live` | **SSE stream**: agent status changes + every new event for that app |
| `GET /api/incidents/{id}/events` | all events of an incident (replay of a finished run in the monitor) |

No authentication (local use). Only actions in state `PENDING` with decision `NEEDS_HUMAN` can be approved; the API
returns 409 otherwise.

## 7. UI (`iim-frontend/`)
React 18 + Vite + TypeScript, React Router, TanStack Query, `react-markdown` (+ GFM tables) for `.md` files, the
browser's PDF viewer for `report.pdf`. Plain CSS with light/dark themes. Vite dev server proxies `/api` to `:8000`.

| Screen | Contents |
|---|---|
| **Dashboard** `/` | One card per application: name, last seen, counts (awaiting approval highlighted), latest incident. |
| **Incident manager** `/apps/:appId` | Table: time, subject (file), status, category, severity, confidence, pending approvals. Filters (status, category), search, newest first. "Awaiting approval" quick filter. |
| **Incident** `/apps/:appId/incidents/:id` | Header: status, severity, category, confidence, subject, times. Tabs: **Summary** (root cause, failing layer and investigation path, what the agent did), **Timeline** (§7b), **Report** (PDF viewer + download), **Change request** (rendered `change.md`), **Actions & approvals** (each action with decision and reasons; Approve / Reject buttons on pending ones open a dialog asking for your name and an optional comment; history of approvals), **Evidence**, **Trace**. |

| **Live monitor** `/apps/:appId/live` | See §7a. Also reachable from the dashboard card ("Agent: investigating …" badge) and from an incident ("Watch / replay run"). |

Root Makefile targets: `web-install`, `web` (:5173), `web-build`.

### 7a. Live agent monitor
```
 ┌ Agent: ● INVESTIGATING  user_20261016.csv  (00:42) ───────────────────────────────────────────────────────┐
 │                                                                                                            │
 │  [Pub/Sub]──▶[Intake]──┬──▶[Audit agent  · BigQuery]──┐                                                    │
 │   incident             │                              ├──▶[Log analyst]──▶[Investigator]──▶[Action planner] │
 │   received             └──▶[GCP agent · Airflow,      │          ▲  more evidence  │            │          │
 │                              Dataflow, Logging, GCS]──┘          └─────────────────┘            ▼          │
 │                                                       [Recorded]◀──[Report]◀──[Executor]◀──[Reviewers]     │
 ├─────────────────────────────────────────────┬──────────────────────────────────────────────────────────────┤
 │ Live activity                               │ Now: GCP agent                                               │
 │ 12:04:31 gcp_agent  tool airflow_task_log ✓ │ Reading the Airflow task log for run_dataflow (attempt 1)…   │
 │ 12:04:29 audit_agent tool get_validation… ✓ │ 3 tool calls · 1.8 s                                         │
 └─────────────────────────────────────────────┴──────────────────────────────────────────────────────────────┘
```
- **Flow diagram** (SVG, laid out from the real workflow steps): the active node pulses, finished nodes turn green
  with their duration, the edge being taken animates (moving dashes), an error turns the node red. Parallel
  gatherers light up together; the investigator → gatherers loop animates when it asks for more evidence. Each node
  shows the systems it touches (BigQuery, Airflow, Dataflow, Logging, GCS, LLM).
- **Activity feed:** the event stream, newest first, with icons per kind (tool call, LLM call, signature match,
  decision, execution, error); click an entry to see its data.
- **Agent status:** online/offline from the heartbeat, idle vs investigating, the current incident and elapsed time;
  when a run ends it shows the outcome (status, root cause, link to the incident) and returns to "Waiting for
  incidents". The last few runs are listed underneath.
- **Replay:** any finished incident can be played back in the same view from its stored events (speed 1× / 4× / instant).

### 7b. Incident timeline
The Timeline tab lists what happened to an incident, oldest first, with the time since the previous step. The header
also shows when the failure happened and when the incident was created. `backend/app/timeline.py` builds it on each
request from data already stored, so there is no migration and older incidents have it too:

| Step | Time comes from |
|---|---|
| File uploaded | `file.generation` in the source event (GCS uses the upload time in microseconds; ignored if implausible) |
| Job registered, Airflow tasks, first Dataflow error, job failed / rejected | source event in `incidents.snapshot` |
| Incident raised | `published_at` of the source event (missing after a replay, which rebuilds the event from the audit tables) |
| Investigation started, duplicate event skipped | `agent_events` (pruned after 30 days, so older incidents don't show it) |
| Investigation finished / failed | `incident_runs` rows written by `df-agent` |
| Incident created in IIM | `incidents.created_at`: the row is written when the first investigation finishes |
| Approved / rejected by a person | `approvals` |

### 7c. LLM guardrails
Log entries with passwords or customer data are withheld from the LLM, and every LLM call is checked and audited
(`llm_calls`, migration 003). `GET /api/incidents/{id}/llm-calls` feeds the Guardrails tab: each call, its verdict, and the
prompt exactly as it was sent. Design: `Sherlock/df-agent.md` §27.

## 8. Makefile (repo root) and running it locally
One Makefile at the repo root runs every part; nothing is run from inside a sub-folder. Each part has its own
`.env` (`database/.env`, `Sherlock/.env`, `backend/.env`) that the part loads itself.

| Prefix | Targets |
|---|---|
| `db-` | `db-setup` (creates database `iim` if missing, applies only new migrations; safe to re-run), `db-reset` (asks to confirm), `db-psql`, `db-prune` (events > 30 days) |
| `agent-` | existing: `agent-venv`, `agent-test`, `agent-listen`, `agent-once`, `agent-replay`, `agent-approve`, `agent-eval`, … |
| `api` | `api-venv`, `api` (run on :8000, auto-reload), `api-test` |
| `web` | `web-install`, `web` (run on :5173), `web-build` |
| all | `make dev`: API + UI together (the agent runs in its own terminal) |

```bash
cp database/.env.example database/.env && make db-setup
# Sherlock/.env: add APP_ID, APP_NAME, DATABASE_URL, ACTIONS_PATH
make agent-venv && make agent-listen               # terminal 1
cp backend/.env.example backend/.env && make api-venv web-install
make dev                                           # terminal 2, then open http://localhost:5173
```

## 9. Out of scope (later)
Login and roles; agents on other machines executing approvals themselves (§3); the generic multi-domain Sherlock;
notifications (Slack/email) when an incident needs approval; importing old incident folders.

## 10. Open points to confirm
1. Names: database `iim`, application id `demo-agent`; API port 8000, UI port 5173.
2. Report files are never edited after a run. Approvals are shown from the database, not appended to `review.md`
   (with GCS, files are write-once per run).
3. Live monitor history: `agent_events` older than 30 days are deleted (`make db-prune`, also run by the agent on start).
