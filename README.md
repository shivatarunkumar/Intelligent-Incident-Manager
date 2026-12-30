# Intelligent-Incident-Manager

Sherlock agents investigate incidents and write an RCA report, a change request and the actions to take (including
the actual code change for code bugs). The IIM UI shows every incident, lets people approve or reject actions, and
watches the agent work live.

| Path | What |
|---|---|
| [`Sherlock/`](Sherlock/) | Incident-response agent (first domain pack: the `dataflow-agent` ingestion pipeline). See [Sherlock/README.md](Sherlock/README.md). |
| `database/` | IIM Postgres schema and migrations |
| `backend/` | IIM API (FastAPI): incidents, report files, approvals, live event stream |
| `iim-frontend/` | IIM UI (React + Vite): dashboard, incident manager, incident page, live agent monitor |
| `Makefile` | One Makefile for every part; run everything from the repo root (`make help`) |

Design: [project.md](project.md) (UI, API, database) and [Sherlock/df-agent.md](Sherlock/df-agent.md) (the agent).

## Getting started on a new machine

### 1. Install the tools (macOS, once)
```bash
brew install python@3.12 node postgresql@17 ollama
brew install --cask google-cloud-sdk
brew services start postgresql@17
echo "export PATH=\"$(brew --prefix)/opt/postgresql@17/bin:\$PATH\"" >> ~/.zshrc && source ~/.zshrc   # psql, createdb
ollama pull llama3.2                    # local LLM (the agent falls back to rules without it)
```
Versions known to work: Python 3.12, Node 24, PostgreSQL 17.

### 2. Clone both repos side by side
The current code is on these branches; `master` only has the first commit until they are merged. Both repos are private,
so sign in to GitHub first (`brew install gh && gh auth login`). Sherlock reads the pipeline code from `../../dataflow-agent` (relative to `Sherlock/`) to propose code changes.
```bash
mkdir -p ~/workspace && cd ~/workspace
git clone -b feat-df-airflow-new https://github.com/shivatarunkumar/dataflow-agent.git
git clone -b feat-google-adk https://github.com/shivatarunkumar/Intelligent-Incident-Manager.git
cd Intelligent-Incident-Manager
```

### 3. Google Cloud access
```bash
gcloud auth login
gcloud auth application-default login   # the agent uses these credentials
gcloud config set project bigquerytarun
```
You need:
- **Read access to the project** (ask the project owner).
- **The pipeline's GCP resources deployed.** These come from the `dataflow-agent` repo (`make gcs-setup` there; see
  its README). Sherlock creates nothing in GCP.
- **Permission to impersonate the agent's service account `dfa-agent`.** The agent runs as `dfa-agent`, not as you.
  The `dataflow-agent` Terraform grants this to **one** person only (`AGENT_OPERATOR`, the project owner). Don't run
  `make gcs-setup` yourself to get it: that would move the grant from the owner to you. Instead, ask the owner to run:
  ```bash
  gcloud iam service-accounts add-iam-policy-binding dfa-agent@bigquerytarun.iam.gserviceaccount.com \
    --member="user:<your-email>" --role="roles/iam.serviceAccountTokenCreator" --project bigquerytarun
  ```
  Then `make gcp-check` should show "you can impersonate dfa-agent".

### 4. Configure the three `.env` files
`make setup` creates them from the examples and stops until every `<your-...>` placeholder is filled in.
| File | What to set |
|---|---|
| `database/.env` | `PGUSER`: your Postgres user (with Homebrew, your macOS username). `PGPASSWORD`: usually empty locally. |
| `Sherlock/.env` | `DATABASE_URL` (same user/password, database `iim`). The `DFA_*` GCP names are already filled in for the shared deployment. Optional: `ANTHROPIC_API_KEY`. |
| `backend/.env` | `DATABASE_URL` (same as above) |

With an empty password, the URL looks like `postgresql://alice:@localhost:5432/iim`. The `.env` files are gitignored;
never commit them.

### 5. Set up and verify
```bash
make setup        # database + tables, agent venv (+ Chromium for PDFs), API venv, UI packages (safe to re-run)
make gcp-check    # GCP resources exist + dfa-agent has every permission it needs; also Postgres and Ollama
make agent-test api-test web-build
```

### 6. Run it
```bash
ollama serve                            # if Ollama isn't already running
make agent-listen                       # terminal 1: the agent
make dev                                # terminal 2: API :8000 + UI :5173 -> open http://localhost:5173
```
Your application (**Demo-Agent**) appears on the dashboard as soon as the agent starts.

### 7. Try it with a real incident
Start Airflow in the pipeline repo (billed while it's up; stop it with `make airflow-down` when you're done), then
upload a file that fails:
```bash
cd ../dataflow-agent && make airflow-up
gcloud storage cp mockdata/customer_20261021.csv gs://bigquerytarun-dfa-landing/landing/   # code bug (encoding)
```
Watch it in **Demo-Agent → Live monitor**. Then open the incident to see the report, the change request and the
recommended code change. Other test files are listed in Sherlock/COMMANDS.md.

## Everyday commands
| Command | What it does |
|---|---|
| `make agent-listen` / `agent-once` | Run the agent (continuously / one event) |
| `make agent-replay JOB_ID=<id>` | Re-investigate a job without Pub/Sub |
| `make api` / `make web` / `make dev` | API, UI, or both |
| `make db-setup` | Create the database and apply new migrations (safe to re-run) |
| `make db-psql` | psql on the IIM database |
| `make gcp-check` | Check everything the agent needs in GCP |
| `make help` | Every target |

## Troubleshooting
| Symptom | Fix |
|---|---|
| `make setup` stops: "replace the <your-...> placeholders" | Edit the `.env` file it names, then run `make setup` again. |
| `role "<name>" does not exist` on `make db-setup` | `PGUSER` in `database/.env` must be an existing Postgres user (Homebrew: your macOS username). |
| `gcp-check`: "cannot impersonate dfa-agent" | Your account needs `roles/iam.serviceAccountTokenCreator` on `dfa-agent` (see step 3). |
| API error `cached plan must not change result type` | The database changed under a running API (older builds). Restart `make api`. |
| Dashboard empty | The agent hasn't started with `DATABASE_URL` set. Check `Sherlock/.env`, then `make agent-listen`. |
| Agent says "IIM database unreachable" | Postgres not running (`brew services start postgresql@17`) or wrong `DATABASE_URL`. |
| No code change on a CODE_BUG incident | Needs `DFA_PIPELINE_REPO` (step 2). llama3.2 often can't write valid edits; set `llm.roles.code_writer` to Claude in `Sherlock/config.yaml` and add `ANTHROPIC_API_KEY`. |
