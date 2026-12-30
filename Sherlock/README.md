# Sherlock

Incident-response agent framework (Google ADK, local Ollama by default). The generic core is in `incident_core/`.
Domain knowledge lives in a **domain pack** (`domains/`) and a **knowledge** folder (`knowledge/`).

The first domain pack is **`dataflow_ingest`** (df-agent). It watches the GCS → Airflow (Composer 3) → Dataflow →
BigQuery ingestion pipeline in the `dataflow-agent` repo. When a file fails, it investigates from the Airflow run down
to the Dataflow error. It writes an incident report and a ServiceNow change request draft, and retries the file itself
when the failure is clearly transient.

```
dataflow-agent pipeline ──▶ Pub/Sub dfa-ingest-errors ──▶ Sherlock (df-agent) ──▶ actions/<job_id>/report.pdf + change.md
                                                                   └──▶ IIM Postgres (UI, approvals, live monitor)
```

## Quick start
```bash
# from the repo root (Intelligent-Incident-Manager/): one Makefile for every part
cp Sherlock/.env.example Sherlock/.env   # names of the pipeline's GCP resources (filled in for the shared bigquerytarun deployment)
make agent-venv         # .venv-agent, incl. Chromium for PDF reports
make agent-test         # offline tests
make agent-listen       # investigate failures as they arrive
```
All commands: **[COMMANDS.md](COMMANDS.md)**. `make help` (at the repo root) lists every target.

## GCP resources
Sherlock **creates no GCP resources**. The `dataflow-agent` repo's Terraform creates everything it uses: the
`dfa-agent` service account and its least-privilege IAM, the error
subscription, and the grant that lets your account impersonate `dfa-agent` (`infra/agent.tf` there). Sherlock only
reads their names from `.env`.

## Repository
| Path | What |
|---|---|
| `incident_core/` | Generic framework: ADK workflow, agents (gatherer, log analyst, investigator, planner, reviewers), policy, LLM factory, report, store, runner CLI |
| `domains/dataflow_ingest/` | Domain pack: event parsing, GCP + Airflow + audit tools, executor (`RETRY_FILE`), change request |
| `knowledge/` | System prompt, signatures, playbooks, policies, runbooks, BQ schemas |
| `evals/` | Recorded incidents for `make agent-eval` |
| `tests/` | Unit and scenario tests (no GCP, no LLM) |
| `config.yaml` | Agent configuration (`${DFA_*}` from `.env`) |
| `df-agent.md` | Design, safety model, report and change request (§23: the move to this repo, §24: brain → knowledge, §26: LangGraph → Google ADK) |

## Prerequisites
Python 3.12, `gcloud` authenticated (application-default credentials) with permission to impersonate `dfa-agent`,
and Ollama with `llama3.2` for the LLM steps (the agent falls back to rules without it).


## IIM integration
With `DATABASE_URL` set, the agent registers its application (`APP_ID`, `APP_NAME`), records every incident, run,
action and approval in the IIM Postgres database (this replaced BigQuery `agent_incidents`), and streams every step to
the live monitor. Incident files go to `ACTIONS_PATH`: a local folder (default `actions`) or `gs://bucket/prefix`.
Approvals from the UI run `python -m incident_core.runner approve --incident <id> --action <id> --decision approve
--actor "<name>" --json`; `make agent-approve INCIDENT=<id>` still works interactively. See `../project.md`.

