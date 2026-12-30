-- Audit of every LLM call (Sherlock/df-agent.md §27). `prompt` is the text exactly as it was sent, after sensitive entries
-- were withheld. A blocked prompt or a rejected answer is never stored. Not pruned with agent_events.
CREATE TABLE llm_calls (
    id             bigserial PRIMARY KEY,
    app_id         text NOT NULL,
    incident_id    text NOT NULL,                    -- no foreign key: the incidents row is written at the end of a run
    ts             timestamptz NOT NULL,
    role           text NOT NULL,                    -- investigator, action_planner, code_writer, ...
    purpose        text,
    model          text NOT NULL,
    hosted         boolean,                          -- true: the prompt left this machine
    verdict        text NOT NULL,                    -- ALLOWED, WITHHELD, BLOCKED, OUTPUT_REJECTED, FAILED
    reason         text,
    findings       jsonb,                            -- {"PASSWORD": 1, "EMAIL": 2}: types and counts, never values
    withheld       integer NOT NULL DEFAULT 0,       -- entries replaced by a stub
    prompt_chars   integer,
    prompt_sha256  text,
    prompt         text,
    response       text,
    duration_s     double precision
);
CREATE INDEX llm_calls_incident ON llm_calls (incident_id, id);
CREATE INDEX llm_calls_app ON llm_calls (app_id, id);
