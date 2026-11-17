-- Real code-change proposals (Sherlock/df-agent.md §25): the recommended edit for a PROPOSE_CODE_CHANGE action.
-- Never applied by the agent; people review it in the UI, then accept or reject it (recorded in approvals).
ALTER TABLE actions
    ADD COLUMN patch              text,    -- git-style unified diff, paths relative to the pipeline repo root
    ADD COLUMN patch_explanation  text,    -- what the change does and why it fixes the root cause
    ADD COLUMN patch_files        jsonb,   -- ["dataflow-job/pipeline/pipeline.py", ...]
    ADD COLUMN patch_problems     jsonb,   -- why no valid change could be produced (when patch is NULL)
    ADD COLUMN review             jsonb;   -- code reviewer: verdict, risk, comments, git apply --check result

-- New action states: ACCEPTED (a person accepted the proposed change) / REJECTED_BY_HUMAN.
COMMENT ON COLUMN actions.state IS
    'PENDING, EXECUTED, FAILED, REJECTED_BY_HUMAN, BLOCKED, INFO, ACCEPTED (proposal accepted by a person)';
