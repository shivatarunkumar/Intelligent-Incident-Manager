# Handy commands: Sherlock (df-agent)

Run everything from the **repo root** (`Intelligent-Incident-Manager/`): there is one Makefile for all parts.
`make help` lists every target. The GCP resources come from the `dataflow-agent`
repo (`make gcs-setup` there); start Airflow there too (`make airflow-up`) and stop it when you're done (`make airflow-down`).

## 1. Setup (once)
```bash
cp Sherlock/.env.example Sherlock/.env   # check the values match `terraform -chdir=infra output` in dataflow-agent
make agent-venv          # .venv-agent + headless Chromium for report PDFs
```

Check that everything the agent needs is in place (read-only):
```bash
make gcp-check     # resources exist + the dfa-agent identity has each permission it needs; also Postgres and the LLM
```

## 2. Local tests (free, no GCP, no LLM)
```bash
make agent-test
make agent-knowledge-check   # knowledge consistency check (runbooks/playbooks cover every signature)
```

## 3. Run the agent (another terminal)
```bash
ollama serve                                   # if Ollama isn't already running (model: llama3.2)
make agent-listen                              # handle error events as they arrive (Ctrl-C to stop)
make agent-once                                # or: handle one pending event, then exit
make agent-replay JOB_ID=<job_id>              # re-investigate a job (no Pub/Sub needed)
make agent-approve INCIDENT=<job_id>           # approve a pending retry after fixing the cause
```
Output per incident in `Sherlock/actions/<job_id>/`:
- `report.pdf`: the incident report
- `change.md`: ServiceNow change request draft, or why none is needed
- `details/`: `report.md`, `evidence.json`, `trace.md`, `llm/`, … (supporting files)

What to expect (test files are uploaded in the dataflow-agent repo, see its COMMANDS.md §5):
| Test file | Failing layer | Root cause |
|---|---|---|
| `customer_20261021.csv` | DATAFLOW | CODE_BUG (encoding) |
| `user_20261016.csv` | DATA | DATA_QUALITY (header) |
| launch-failure test | AIRFLOW | CONFIG (template not found) |

## 4. Evals and tooling
```bash
make agent-eval-add INCIDENT=<id> EXPECTED=CONFIG [NOTE="..."]   # save an incident as an eval case
make agent-eval                                                  # replay eval cases, report root-cause accuracy
make agent-graph [PNG=1]                                         # draw the workflow to graph.mmd (graph.png)
```
