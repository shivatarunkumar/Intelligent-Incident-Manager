# Sherlock: incident-response agent framework (domain pack: dataflow_ingest). See df-agent.md.
# GCP resources (pipeline + the agent's SA/IAM/agent_incidents table) are created by the pipeline repo
# (dataflow-agent/infra). Sherlock creates nothing; it reads their names from .env (copy .env.example).

-include .env

# Expanded into config.yaml (${VAR:-default}); empty or unset falls back to the default there.
AGENT_ENV_VARS := DFA_PROJECT_ID DFA_REGION DFA_LANDING_BUCKET DFA_DATAFLOW_BUCKET DFA_ERROR_SUBSCRIPTION \
                  DFA_AUDIT_DATASET DFA_COMPOSER_ENV DFA_AGENT_SA DFA_DATAFLOW_SA \
                  DFA_PIPELINE_REPO DFA_CHANGE_GROUP DFA_CHANGE_REQUESTER OLLAMA_BASE_URL ANTHROPIC_API_KEY
export $(AGENT_ENV_VARS)

AGENT_VENV   := .venv-agent
AGENT_PYTHON := $(abspath $(AGENT_VENV)/bin/python)

.PHONY: help env-check agent-venv agent-pdf-setup agent-test agent-listen agent-once agent-replay agent-approve \
        agent-knowledge-check agent-eval agent-eval-add agent-graph

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-22s %s\n", $$1, $$2}'

env-check: ## Check that .env exists (cp .env.example .env)
	@test -f .env || { echo "No .env - run 'cp .env.example .env' and check the values."; exit 1; }

agent-venv: ## Create .venv-agent with df-agent dependencies, incl. Chromium for PDF reports
	python3.12 -m venv $(AGENT_VENV)
	$(AGENT_VENV)/bin/pip install --upgrade pip
	$(AGENT_VENV)/bin/pip install -r requirements.txt
	$(MAKE) agent-pdf-setup

agent-pdf-setup: ## Install headless Chromium (~150 MB, once) used to render incident report PDFs
	$(AGENT_VENV)/bin/playwright install chromium

agent-test: ## df-agent unit + scenario tests (no GCP, no LLM)
	$(AGENT_PYTHON) -m pytest -q tests

agent-knowledge-check: ## Check runbook/playbook coverage (knowledge/schemas are maintained here by hand)
	$(AGENT_PYTHON) -m incident_core.runner knowledge-check

agent-listen: env-check ## Run the agent: handle error events one at a time (Ctrl-C to stop)
	$(AGENT_PYTHON) -m incident_core.runner listen

agent-once: env-check ## Handle at most one pending error event, then exit
	$(AGENT_PYTHON) -m incident_core.runner once

agent-replay: env-check ## Re-investigate a job without Pub/Sub: make agent-replay JOB_ID=<job_id>
	@test -n "$(JOB_ID)" || { echo "Usage: make agent-replay JOB_ID=<job_id>"; exit 1; }
	$(AGENT_PYTHON) -m incident_core.runner replay --ref $(JOB_ID)

agent-eval: env-check ## Replay recorded incidents (evals/cases) and report root-cause accuracy (offline)
	$(AGENT_PYTHON) -m incident_core.runner eval

agent-eval-add: ## Save an incident as an eval case: make agent-eval-add INCIDENT=<id> EXPECTED=CONFIG [NOTE="..."]
	@test -n "$(INCIDENT)" -a -n "$(EXPECTED)" || { echo "Usage: make agent-eval-add INCIDENT=<id> EXPECTED=<CATEGORY>"; exit 1; }
	$(AGENT_PYTHON) -m incident_core.runner eval-add --incident $(INCIDENT) --expected $(EXPECTED) --note "$(NOTE)"

agent-graph: ## Draw the agent workflow to graph.mmd (offline); PNG=1 also renders graph.png via mermaid.ink
	$(AGENT_PYTHON) -m incident_core.runner graph $(if $(PNG),--png,)

agent-approve: env-check ## Approve pending non-code actions (e.g. retries): make agent-approve INCIDENT=<job_id>
	@test -n "$(INCIDENT)" || { echo "Usage: make agent-approve INCIDENT=<incident_id>"; exit 1; }
	$(AGENT_PYTHON) -m incident_core.runner approve --incident $(INCIDENT)
