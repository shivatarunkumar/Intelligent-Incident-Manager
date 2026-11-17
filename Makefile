# Intelligent Incident Manager: one Makefile for every part. Run everything from the repo root; `make help` lists targets.
#   database/       IIM Postgres schema + migrations   (config: database/.env)
#   Sherlock/       incident-response agent             (config: Sherlock/.env)
#   backend/        IIM API (FastAPI, :8000)            (config: backend/.env)
#   iim-frontend/   IIM UI (React + Vite, :5173)
# Each part reads its own .env when it starts; this Makefile only runs commands.

SHERLOCK     := Sherlock
AGENT_VENV   := $(SHERLOCK)/.venv-agent
AGENT_PYTHON := $(abspath $(AGENT_VENV)/bin/python)
API_VENV     := backend/.venv
API_PYTHON   := $(abspath $(API_VENV)/bin/python)

.PHONY: setup help agent-env-check agent-venv agent-pdf-setup agent-test agent-knowledge-check agent-listen agent-once \
        agent-replay agent-approve agent-eval agent-eval-add agent-graph gcp-check \
        db-setup db-reset db-psql db-prune api-venv api api-test web-install web web-build dev

setup: ## First-time setup (new machine): checks the .env files, creates the database, installs every dependency
	@missing=0; for part in database Sherlock backend; do \
	  if [ ! -f $$part/.env ]; then cp $$part/.env.example $$part/.env; echo "created $$part/.env from the example"; fi; \
	  if grep -q '<your-' $$part/.env; then echo "  -> edit $$part/.env: replace the <your-...> placeholders"; missing=1; fi; \
	done; \
	if [ $$missing = 1 ]; then echo "Fill in the placeholders above, then run 'make setup' again."; exit 1; fi
	$(MAKE) db-setup
	$(MAKE) agent-venv
	$(MAKE) api-venv
	$(MAKE) web-install
	@echo; echo "Setup done. Next: 'make gcp-check', then 'make agent-listen' (terminal 1) and 'make dev' (terminal 2)."

help:
	@grep -hE '^[a-z-]+:.*?## ' $(firstword $(MAKEFILE_LIST)) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-22s %s\n", $$1, $$2}'

# --- Sherlock: incident-response agent ------------------------------------------------------------------------
# GCP resources come from the dataflow-agent repo; Sherlock creates none and reads their names from Sherlock/.env.

agent-env-check: ## Check that Sherlock/.env exists (cp Sherlock/.env.example Sherlock/.env)
	@test -f $(SHERLOCK)/.env || { echo "No $(SHERLOCK)/.env - run 'cp $(SHERLOCK)/.env.example $(SHERLOCK)/.env' and check the values."; exit 1; }

agent-venv: ## Create Sherlock/.venv-agent with the agent's dependencies, incl. Chromium for PDF reports
	python3.12 -m venv $(AGENT_VENV)
	$(AGENT_VENV)/bin/pip install --upgrade pip
	$(AGENT_VENV)/bin/pip install -r $(SHERLOCK)/requirements.txt
	$(MAKE) agent-pdf-setup

agent-pdf-setup: ## Install headless Chromium (~150 MB, once) used to render incident report PDFs
	$(AGENT_VENV)/bin/playwright install chromium

agent-test: ## Agent unit + scenario tests (no GCP, no LLM)
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m pytest -q tests

agent-knowledge-check: ## Check runbook/playbook coverage (Sherlock/knowledge/schemas are maintained by hand)
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner knowledge-check

agent-listen: agent-env-check ## Run the agent: handle error events one at a time (Ctrl-C to stop)
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner listen

agent-once: agent-env-check ## Handle at most one pending error event, then exit
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner once

agent-replay: agent-env-check ## Re-investigate a job without Pub/Sub: make agent-replay JOB_ID=<job_id>
	@test -n "$(JOB_ID)" || { echo "Usage: make agent-replay JOB_ID=<job_id>"; exit 1; }
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner replay --ref $(JOB_ID)

agent-eval: agent-env-check ## Replay recorded incidents (Sherlock/evals/cases) and report root-cause accuracy (offline)
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner eval

agent-eval-add: ## Save an incident as an eval case: make agent-eval-add INCIDENT=<id> EXPECTED=CONFIG [NOTE="..."]
	@test -n "$(INCIDENT)" -a -n "$(EXPECTED)" || { echo "Usage: make agent-eval-add INCIDENT=<id> EXPECTED=<CATEGORY>"; exit 1; }
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner eval-add --incident $(INCIDENT) --expected $(EXPECTED) --note "$(NOTE)"

agent-graph: ## Draw the agent workflow to Sherlock/graph.mmd (offline); PNG=1 also renders graph.png via mermaid.ink
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner graph $(if $(PNG),--png,)

agent-approve: agent-env-check ## Approve pending non-code actions (e.g. retries): make agent-approve INCIDENT=<job_id>
	@test -n "$(INCIDENT)" || { echo "Usage: make agent-approve INCIDENT=<incident_id>"; exit 1; }
	cd $(SHERLOCK) && $(AGENT_PYTHON) -m incident_core.runner approve --incident $(INCIDENT)

gcp-check: ## Check every GCP resource the agent needs exists AND that its identity can use it (read-only)
	bash $(SHERLOCK)/scripts/gcp_check.sh

# --- database: IIM Postgres (database/db.sh reads database/.env) ------------------------------------------------

db-setup: ## Create the IIM database if missing, then apply only new migrations (safe to run any time)
	bash database/db.sh setup

db-reset: ## Drop and recreate the IIM database with ALL its data (asks to confirm; CONFIRM=yes skips)
	CONFIRM=$(CONFIRM) bash database/db.sh reset

db-psql: ## Open psql on the IIM database
	bash database/db.sh psql

db-prune: ## Delete live-monitor events older than DAYS (default 30)
	DAYS=$(DAYS) bash database/db.sh prune

# --- backend: IIM API (reads backend/.env) -----------------------------------------------------------------------

api-venv: ## Create backend/.venv with the API's dependencies
	python3.12 -m venv $(API_VENV)
	$(API_VENV)/bin/pip install --upgrade pip
	$(API_VENV)/bin/pip install -r backend/requirements.txt

api: ## Run the API on :8000 with auto-reload
	cd backend && $(API_PYTHON) -m uvicorn app.main:app --reload --port 8000

api-test: ## API unit tests (no database needed)
	cd backend && $(API_PYTHON) -m pytest -q tests

# --- iim-frontend: IIM web app --------------------------------------------------------------------------------------

web-install: ## Install the web app's npm dependencies
	cd iim-frontend && npm install

web: ## Run the web app on :5173 (proxies /api to :8000)
	cd iim-frontend && npm run dev

web-build: ## Type-check and build the web app into iim-frontend/dist
	cd iim-frontend && npm run build

dev: ## API + web app together (Ctrl-C stops both); run the agent in another terminal with make agent-listen
	$(MAKE) -j2 api web
