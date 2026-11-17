#!/usr/bin/env bash
# make gcp-check: are the GCP resources Sherlock needs there, and can the agent's identity use them?
#
#   1. Exists      - checked with YOUR application-default credentials (what `gcloud auth application-default login` set).
#   2. Agent access - a token for DFA_AGENT_SA (impersonated, exactly as the agent does) asks Google whether that
#                     identity holds each permission the agent needs (testIamPermissions: nothing is read or changed).
#   3. Other       - IIM Postgres and the LLM (not GCP, but the agent needs them to run).
#
# Reads Sherlock/.env. Read-only: only GET and testIamPermissions calls. Exit code 1 if anything required fails.
set -uo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"   # Sherlock/
ENV_FILE="$DIR/.env"
[[ -f "$ENV_FILE" ]] || { echo "No Sherlock/.env - run 'cp Sherlock/.env.example Sherlock/.env' first."; exit 1; }
while IFS= read -r line || [[ -n "$line" ]]; do            # KEY=value lines; values may contain spaces
  [[ "$line" =~ ^[[:space:]]*# || "$line" != *=* ]] && continue
  key="${line%%=*}"; key="${key//[[:space:]]/}"; value="${line#*=}"
  [[ -z "${!key:-}" ]] && export "$key=$value"            # shell variables win, as in the agent
done < "$ENV_FILE"

PROJECT="${DFA_PROJECT_ID:-bigquerytarun}"
REGION="${DFA_REGION:-europe-west2}"
AUDIT="${DFA_AUDIT_DATASET:-file_audit}"
COMPOSER="${DFA_COMPOSER_ENV:-dfa-composer}"
SA="${DFA_AGENT_SA:-}"
TMP="$(mktemp)"; trap 'rm -f "$TMP"' EXIT
FAILED=0; WARNED=0

if [[ -t 1 ]]; then G=$'\e[32m'; R=$'\e[31m'; Y=$'\e[33m'; B=$'\e[1m'; N=$'\e[0m'; else G= R= Y= B= N=; fi
ok()   { echo "  ${G}✓${N} $*"; }
bad()  { echo "  ${R}✗${N} $*"; FAILED=$((FAILED + 1)); }
warn() { echo "  ${Y}!${N} $*"; WARNED=$((WARNED + 1)); }
section() { echo; echo "${B}$*${N}"; }

# call METHOD URL TOKEN [JSON] -> sets CODE (HTTP status) and BODY
call() {
  local args=(-s -o "$TMP" -w '%{http_code}' -X "$1" -H "Authorization: Bearer $3")
  # Your user credentials need a quota project for some APIs; the agent's token must not send one.
  [[ "$3" == "${USER_TOKEN:-}" ]] && args+=(-H "x-goog-user-project: $PROJECT")
  [[ -n "${4:-}" ]] && args+=(-H "Content-Type: application/json" -d "$4")
  CODE="$(curl "${args[@]}" "$2" 2>/dev/null || echo 000)"; BODY="$(cat "$TMP")"
}
# jget PYTHON_EXPR -> evaluates against the JSON body as `d` (empty on error)
jget() { python3 -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(eval(sys.argv[1]))' "$1" <<<"$BODY" 2>/dev/null; }
# missing PERM... -> prints the permissions NOT granted in BODY ("permissions": [...])
missing() { python3 -c 'import json,sys; got=set(json.loads(sys.stdin.read() or "{}").get("permissions",[])); print(" ".join(p for p in sys.argv[1:] if p not in got))' "$@" <<<"$BODY" 2>/dev/null; }
err() { jget 'd.get("error",{}).get("message","")' | head -c 160; }

echo "${B}Sherlock GCP check${N}  project=$PROJECT region=$REGION agent=${SA:-<your own credentials>}"

# --- prerequisites -----------------------------------------------------------------------------------------
section "Prerequisites"
for tool in gcloud curl python3; do
  command -v "$tool" >/dev/null && ok "$tool installed" || { bad "$tool not found"; exit 1; }
done
USER_TOKEN="$(gcloud auth application-default print-access-token 2>/dev/null)"
if [[ -n "$USER_TOKEN" ]]; then
  ok "application-default credentials (the agent's source identity)"
else
  bad "no application-default credentials: run 'gcloud auth application-default login'"; exit 1
fi
call GET "https://cloudresourcemanager.googleapis.com/v1/projects/$PROJECT" "$USER_TOKEN"
[[ "$CODE" == 200 ]] && ok "project $PROJECT ($(jget 'd.get("lifecycleState")'))" || bad "project $PROJECT: HTTP $CODE $(err)"

# --- 1. resources exist --------------------------------------------------------------------------------------
section "1. Resources exist (created by the dataflow-agent repo: make gcs-setup)"
exists() { # label url [optional]
  call GET "$2" "$USER_TOKEN"
  if [[ "$CODE" == 200 ]]; then ok "$1"
  elif [[ -n "${3:-}" ]]; then warn "$1: not found ($3)"
  else bad "$1: HTTP $CODE $(err)"; fi
}
[[ -n "${DFA_ERROR_SUBSCRIPTION:-}" ]] \
  && exists "Pub/Sub subscription $DFA_ERROR_SUBSCRIPTION" "https://pubsub.googleapis.com/v1/projects/$PROJECT/subscriptions/$DFA_ERROR_SUBSCRIPTION" \
  || bad "DFA_ERROR_SUBSCRIPTION is not set in Sherlock/.env"
for b in "${DFA_LANDING_BUCKET:-}" "${DFA_DATAFLOW_BUCKET:-}"; do
  [[ -n "$b" ]] && exists "bucket gs://$b" "https://storage.googleapis.com/storage/v1/b/$b"
done
[[ -z "${DFA_LANDING_BUCKET:-}" || -z "${DFA_DATAFLOW_BUCKET:-}" ]] && bad "DFA_LANDING_BUCKET / DFA_DATAFLOW_BUCKET not set in Sherlock/.env"
exists "BigQuery dataset $AUDIT" "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT/datasets/$AUDIT"
for t in job_metadata validation_metadata; do
  exists "BigQuery table $AUDIT.$t" "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT/datasets/$AUDIT/tables/$t"
done
[[ -n "$SA" ]] && exists "service account $SA (agent)" "https://iam.googleapis.com/v1/projects/-/serviceAccounts/$SA"
[[ -n "${DFA_DATAFLOW_SA:-}" ]] && exists "service account $DFA_DATAFLOW_SA (Dataflow workers)" "https://iam.googleapis.com/v1/projects/-/serviceAccounts/$DFA_DATAFLOW_SA"
call GET "https://composer.googleapis.com/v1/projects/$PROJECT/locations/$REGION/environments/$COMPOSER" "$USER_TOKEN"
if [[ "$CODE" == 200 ]]; then
  state="$(jget 'd.get("state")')"
  [[ "$state" == RUNNING ]] && ok "Composer $COMPOSER RUNNING" || warn "Composer $COMPOSER is $state (Airflow lookups fail until RUNNING)"
elif [[ "$CODE" == 404 ]]; then
  warn "Composer $COMPOSER is down: Airflow lookups fail until 'make airflow-up' (dataflow-agent). Files wait on Pub/Sub."
else
  bad "Composer $COMPOSER: HTTP $CODE $(err)"
fi
ACTIONS="${ACTIONS_PATH:-actions}"
if [[ "$ACTIONS" == gs://* ]]; then
  ACTIONS_BUCKET="${ACTIONS#gs://}"; ACTIONS_BUCKET="${ACTIONS_BUCKET%%/*}"
  exists "incident files bucket gs://$ACTIONS_BUCKET (ACTIONS_PATH)" "https://storage.googleapis.com/storage/v1/b/$ACTIONS_BUCKET"
else
  ok "incident files go to a local folder ($ACTIONS); no bucket needed"
fi

# --- 2. agent access ------------------------------------------------------------------------------------------
section "2. The agent's identity can use them (testIamPermissions as ${SA:-you})"
if [[ -n "$SA" ]]; then
  call POST "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/$SA:generateAccessToken" "$USER_TOKEN" \
       '{"scope":["https://www.googleapis.com/auth/cloud-platform"],"lifetime":"300s"}'
  AGENT_TOKEN="$(jget 'd.get("accessToken","")')"
  if [[ -n "$AGENT_TOKEN" ]]; then
    ok "you can impersonate $SA (roles/iam.serviceAccountTokenCreator via agent_operator)"
  else
    bad "cannot impersonate $SA: $(err). The dataflow-agent Terraform grants it to AGENT_OPERATOR (make gcs-setup)."
    AGENT_TOKEN=""
  fi
else
  warn "DFA_AGENT_SA is empty: the agent runs with your own credentials (fine locally, not least-privilege)"
  AGENT_TOKEN="$USER_TOKEN"
fi

perms() { # label method url json perm...  -> ok if every perm is granted
  local label="$1" method="$2" url="$3" body="$4"; shift 4
  call "$method" "$url" "$AGENT_TOKEN" "$body"
  if [[ "$CODE" != 200 ]]; then bad "$label: HTTP $CODE $(err)"; return; fi
  local gaps; gaps="$(missing "$@")"
  [[ -z "$gaps" ]] && ok "$label" || bad "$label: missing $gaps"
}
q() { python3 -c 'import json,sys; print(json.dumps({"permissions": sys.argv[1:]}))' "$@"; }

if [[ -n "$AGENT_TOKEN" ]]; then
  perms "project: logs, Dataflow jobs, Composer/Airflow, BigQuery queries, quotas, IAM review" POST \
    "https://cloudresourcemanager.googleapis.com/v1/projects/$PROJECT:testIamPermissions" \
    "$(q logging.logEntries.list dataflow.jobs.get dataflow.jobs.list dataflow.messages.list composer.environments.get \
         bigquery.jobs.create compute.regions.get resourcemanager.projects.getIamPolicy iam.roles.get)" \
    logging.logEntries.list dataflow.jobs.get dataflow.jobs.list dataflow.messages.list composer.environments.get \
    bigquery.jobs.create compute.regions.get resourcemanager.projects.getIamPolicy iam.roles.get
  [[ -n "${DFA_ERROR_SUBSCRIPTION:-}" ]] && perms "pull error events from $DFA_ERROR_SUBSCRIPTION" POST \
    "https://pubsub.googleapis.com/v1/projects/$PROJECT/subscriptions/$DFA_ERROR_SUBSCRIPTION:testIamPermissions" \
    "$(q pubsub.subscriptions.consume)" pubsub.subscriptions.consume
  for t in job_metadata validation_metadata; do
    perms "read $AUDIT.$t" POST \
      "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT/datasets/$AUDIT/tables/$t:testIamPermissions" \
      "$(q bigquery.tables.get bigquery.tables.getData)" bigquery.tables.get bigquery.tables.getData
  done
  bucket_perms() { # label bucket perm...
    local label="$1" bucket="$2"; shift 2
    local qs; qs="$(printf '&permissions=%s' "$@")"
    call GET "https://storage.googleapis.com/storage/v1/b/$bucket/iam/testPermissions?${qs#&}" "$AGENT_TOKEN"
    if [[ "$CODE" != 200 ]]; then bad "$label: HTTP $CODE $(err)"; return; fi
    local gaps; gaps="$(missing "$@")"
    [[ -z "$gaps" ]] && ok "$label" || bad "$label: missing $gaps"
  }
  [[ -n "${DFA_LANDING_BUCKET:-}" ]] && bucket_perms "landing bucket: read + create-only retries" "$DFA_LANDING_BUCKET" \
    storage.objects.get storage.objects.list storage.objects.create
  [[ -n "${DFA_DATAFLOW_BUCKET:-}" ]] && bucket_perms "Dataflow bucket: read templates/staging" "$DFA_DATAFLOW_BUCKET" \
    storage.objects.get storage.objects.list
  [[ -n "${ACTIONS_BUCKET:-}" ]] && bucket_perms "incident files bucket: write reports (+ history moves)" "$ACTIONS_BUCKET" \
    storage.objects.get storage.objects.list storage.objects.create storage.objects.delete
  # Least privilege: the agent must NOT be able to delete or overwrite in the landing bucket.
  if [[ -n "${DFA_LANDING_BUCKET:-}" && -n "$SA" ]]; then
    call GET "https://storage.googleapis.com/storage/v1/b/$DFA_LANDING_BUCKET/iam/testPermissions?permissions=storage.objects.delete" "$AGENT_TOKEN"
    [[ "$(jget '"storage.objects.delete" in d.get("permissions",[])')" == False ]] \
      && ok "safety: the agent cannot delete files in the landing bucket" \
      || warn "safety: the agent CAN delete in gs://$DFA_LANDING_BUCKET (expected create-only)"
  fi
fi

# --- 3. other things the agent needs -------------------------------------------------------------------------
section "3. Other (not GCP)"
if [[ -n "${DATABASE_URL:-}" ]]; then
  if command -v psql >/dev/null; then
    if psql "$DATABASE_URL" -X -tAc "SELECT count(*) FROM schema_migrations" >/dev/null 2>&1; then
      ok "IIM Postgres reachable, migrations applied ($(psql "$DATABASE_URL" -X -tAc "SELECT string_agg(version, ', ' ORDER BY version) FROM schema_migrations"))"
    else
      bad "IIM Postgres not reachable or not set up: check DATABASE_URL, then 'make db-setup'"
    fi
  else
    warn "psql not installed: IIM Postgres not checked"
  fi
else
  warn "DATABASE_URL not set: incidents stay in the local log and won't appear in the UI"
fi
OLLAMA="${OLLAMA_BASE_URL:-http://localhost:11434}"
if curl -s -m 3 "$OLLAMA/api/tags" >/dev/null 2>&1; then ok "Ollama reachable at $OLLAMA"
else warn "Ollama not reachable at $OLLAMA ('ollama serve'); LLM steps fall back to rules unless roles use Anthropic"; fi
if grep -Eq '^[^#]*provider:[[:space:]]*anthropic' "$DIR/config.yaml"; then
  [[ -n "${ANTHROPIC_API_KEY:-}" ]] && ok "ANTHROPIC_API_KEY set (config.yaml uses Anthropic)" \
    || bad "config.yaml uses provider anthropic but ANTHROPIC_API_KEY is not set in Sherlock/.env"
fi
if [[ -n "${DFA_PIPELINE_REPO:-}" ]]; then
  repo="$DFA_PIPELINE_REPO"; [[ "$repo" != /* ]] && repo="$DIR/$repo"
  [[ -d "$repo/.git" ]] && ok "pipeline repo for code changes: $(cd "$repo" && pwd)" \
    || warn "DFA_PIPELINE_REPO=$DFA_PIPELINE_REPO is not a git checkout: no code-change proposals"
fi

echo
if [[ "$FAILED" -gt 0 ]]; then
  echo "${R}${B}$FAILED check(s) failed${N}, $WARNED warning(s)."; exit 1
fi
echo "${G}${B}All required checks passed${N} ($WARNED warning(s))."
