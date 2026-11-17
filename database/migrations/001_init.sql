-- IIM schema v1 (project.md §4). Applied by `make db-migrate`; each file runs once, in order, in one transaction.

-- One row per application whose Sherlock agent reports here (the agent upserts its own row on start).
CREATE TABLE applications (
    app_id        text PRIMARY KEY,                  -- e.g. demo-agent (APP_ID in Sherlock/.env)
    name          text NOT NULL,                     -- e.g. Demo-Agent (APP_NAME)
    description   text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz
);

-- Current state of each incident (one row per incident, updated by every run and approval).
CREATE TABLE incidents (
    incident_id    text PRIMARY KEY,
    app_id         text NOT NULL REFERENCES applications (app_id) ON DELETE CASCADE,
    subject        text,                             -- e.g. the failed file
    title          text,
    event_status   text,                             -- status in the source event (FAILED, REJECTED, ...)
    status         text NOT NULL,                    -- AUTO_RESOLVED, AWAITING_HUMAN, APPROVED_BY_HUMAN, REJECTED_BY_HUMAN,
                                                     -- NO_INCIDENT, DUPLICATE, ERROR
    severity       text,
    category       text,
    confidence     double precision,
    root_cause     text,                             -- one-line summary
    artifacts_uri  text,                             -- folder with report.pdf, change.md, details/ (local path or gs://)
    snapshot       jsonb,                            -- event, root cause, plan, decisions, executed (what state.json holds)
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX incidents_app_updated ON incidents (app_id, updated_at DESC);
CREATE INDEX incidents_status ON incidents (status);

-- Append-only history: every agent run, error and approval (replaces BigQuery file_audit.agent_incidents).
-- Also the source of the policy's duplicate check and retry counting.
CREATE TABLE incident_runs (
    id                    bigserial PRIMARY KEY,
    incident_id           text NOT NULL,
    app_id                text NOT NULL REFERENCES applications (app_id) ON DELETE CASCADE,
    subject               text,
    event_status          text,
    status                text NOT NULL,
    severity              text,
    category              text,
    confidence            double precision,
    root_cause            text,
    actions               jsonb,
    decisions             jsonb,
    executed_actions      jsonb,
    executed_retry_count  integer NOT NULL DEFAULT 0,
    report_path           text,
    llm_models            jsonb,
    actor                 text,
    created_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX incident_runs_incident ON incident_runs (incident_id, created_at);
CREATE INDEX incident_runs_subject ON incident_runs (app_id, subject, created_at);

-- Actions planned by the latest run of an incident, with the policy decision and what happened to them.
CREATE TABLE actions (
    id           bigserial PRIMARY KEY,
    incident_id  text NOT NULL REFERENCES incidents (incident_id) ON DELETE CASCADE,
    seq          integer NOT NULL,                   -- position in the plan (0-based)
    type         text NOT NULL,                      -- RETRY_FILE, PROPOSE_DATA_FIX, ...
    params       jsonb,
    description  text,
    steps        jsonb,
    decision     text,                               -- AUTO_APPROVED, NEEDS_HUMAN, REPORT, REJECTED (policy)
    reasons      jsonb,
    state        text NOT NULL,                      -- PENDING, EXECUTED, FAILED, REJECTED_BY_HUMAN, BLOCKED, INFO
    result       jsonb,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (incident_id, seq)
);

-- Human decisions on actions (UI or `make agent-approve`).
CREATE TABLE approvals (
    id           bigserial PRIMARY KEY,
    incident_id  text NOT NULL REFERENCES incidents (incident_id) ON DELETE CASCADE,
    action_id    bigint REFERENCES actions (id) ON DELETE SET NULL,   -- NULL once a re-run replaced the plan
    action_type  text NOT NULL,
    decision     text NOT NULL CHECK (decision IN ('APPROVE', 'REJECT')),
    actor        text NOT NULL,                      -- typed name (no login yet)
    comment      text,
    status       text NOT NULL,                      -- DONE, FAILED, BLOCKED, REJECTED
    result       jsonb,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX approvals_incident ON approvals (incident_id, created_at);

-- Live monitor: every trace step the agent records (project.md §7a). Pruned after 30 days (make db-prune).
CREATE TABLE agent_events (
    id           bigserial PRIMARY KEY,
    app_id       text NOT NULL,
    incident_id  text,
    ts           timestamptz NOT NULL,
    elapsed_s    double precision,
    node         text,                               -- intake, audit_agent, gcp_agent, log_analyst, investigator, ...
    kind         text,                               -- start, end, tool, llm, signature, decision, execution, note, error
    message      text,
    duration_s   double precision,
    data         jsonb
);
CREATE INDEX agent_events_incident ON agent_events (incident_id, id);
CREATE INDEX agent_events_app ON agent_events (app_id, id);
CREATE INDEX agent_events_ts ON agent_events (ts);

-- What each application's agent is doing right now (heartbeat every ~30 s).
CREATE TABLE agent_status (
    app_id        text PRIMARY KEY REFERENCES applications (app_id) ON DELETE CASCADE,
    state         text NOT NULL,                     -- IDLE, INVESTIGATING, STOPPED
    incident_id   text,
    host          text,
    pid           integer,
    started_at    timestamptz,
    heartbeat_at  timestamptz NOT NULL DEFAULT now()
);

-- Announce new events and status changes to listeners (the API streams them to the browser).
-- Payloads stay tiny (ids only): NOTIFY is limited to 8000 bytes; listeners read the row.
CREATE FUNCTION notify_agent_event() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('iim_live', json_build_object('type', 'event', 'id', NEW.id, 'app_id', NEW.app_id,
                                                    'incident_id', NEW.incident_id)::text);
    RETURN NEW;
END $$;

CREATE FUNCTION notify_agent_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('iim_live', json_build_object('type', 'status', 'app_id', NEW.app_id)::text);
    RETURN NEW;
END $$;

CREATE TRIGGER agent_events_notify AFTER INSERT ON agent_events
    FOR EACH ROW EXECUTE FUNCTION notify_agent_event();
CREATE TRIGGER agent_status_notify AFTER INSERT OR UPDATE ON agent_status
    FOR EACH ROW EXECUTE FUNCTION notify_agent_status();
