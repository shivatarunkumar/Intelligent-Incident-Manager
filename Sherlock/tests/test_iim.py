"""IIM integration (project.md §5): action states, ACTIONS_PATH handling, approvals via the Postgres store.
No database needed: the Postgres store's methods are replaced by an in-memory fake."""

import json

import pytest

from incident_core import artifacts
from incident_core.config import load_config
from incident_core.runner import cmd_approve
from incident_core.store import (BLOCKED, EXECUTED, INFO, PENDING, REJECTED_BY_HUMAN, CompositeStore,
                                 LocalIncidentStore, PostgresIncidentStore, action_states)

RETRY = {"type": "RETRY_FILE", "description": "retry",
         "params": {"bucket": "test-landing", "source": "invalid/c.csv", "destination": "landing/c.csv"}}
FIX = {"type": "PROPOSE_DATA_FIX", "params": {}, "description": "fix the header"}
GOOD_FACTS = {"source_exists": True, "destination_exists": False, "retries_24h": 0}


def test_action_states_follow_decisions_and_execution():
    plan = [RETRY, FIX, {"type": "RETRY_FILE", "params": {}}, {"type": "DELETE_FILE", "params": {}}]
    decisions = [{"decision": "AUTO_APPROVED"}, {"decision": "REPORT"}, {"decision": "NEEDS_HUMAN"},
                 {"decision": "REJECTED", "reasons": ["forbidden"]}]
    executed = [{"action_type": "RETRY_FILE", "status": "DONE", "result": {"copied": True}}]
    states = action_states(plan, decisions, executed)
    assert [s for s, _ in states] == [EXECUTED, INFO, PENDING, BLOCKED]
    assert states[0][1] == {"copied": True}


@pytest.mark.parametrize("value, gcs", [("gs://my-bucket/sherlock/", True), ("actions", False)])
def test_actions_path_local_or_gcs(monkeypatch, value, gcs):
    monkeypatch.setenv("ACTIONS_PATH", value)
    cfg = load_config()
    assert artifacts.is_gcs(cfg) is gcs
    if gcs:
        assert artifacts.uri_for(cfg, "abc") == "gs://my-bucket/sherlock/abc"
        assert cfg["actions_dir"].endswith("actions-staging")  # files are staged locally, then uploaded
    else:
        assert artifacts.uri_for(cfg, "abc") == f"{cfg['actions_dir']}/abc"


class FakePostgres(PostgresIncidentStore):
    def __init__(self, snapshot, actions):
        super().__init__(db=None, app_id="demo-agent", app_name="Demo-Agent")
        self.incident = {"incident_id": "inc-1", "status": "AWAITING_HUMAN", "snapshot": snapshot}
        self.actions = actions
        self.approvals, self.runs = [], []

    def get_incident(self, incident_id):
        return self.incident

    def pending_actions(self, incident_id):
        return [a for a in self.actions if a["state"] == PENDING and a["decision"] == "NEEDS_HUMAN"]

    def resolve_action(self, action_id, state, result):
        next(a for a in self.actions if a["id"] == action_id).update(state=state, result=result)

    def add_approval(self, *args):
        self.approvals.append(args)

    def record(self, row):
        self.runs.append(row)


class FakePack:
    def __init__(self, facts):
        self.facts, self.executed = facts, []

    def config_values(self):
        return {"landing_bucket": "test-landing"}

    def policy_facts(self, action, event, root_cause):
        return self.facts

    def execute(self, action, incident_id):
        self.executed.append(action["type"])
        return {"copied_to": action["params"]["destination"]}


def _setup(cfg, facts=GOOD_FACTS):
    snapshot = {"incident_id": "inc-1", "status": "AWAITING_HUMAN", "event": {"subject": "c.csv", "status": "FAILED"},
                "root_cause": {"category": "CONFIG"}, "plan": [FIX, RETRY],
                "decisions": [{"decision": "REPORT", "reasons": ["manual"]}, {"decision": "NEEDS_HUMAN", "reasons": ["x"]}]}
    actions = [{"id": 10, "seq": 0, "state": INFO, "decision": "REPORT"},
               {"id": 11, "seq": 1, "state": PENDING, "decision": "NEEDS_HUMAN"}]
    pg = FakePostgres(snapshot, actions)
    return pg, CompositeStore(pg, LocalIncidentStore(cfg["state_dir"])), FakePack(facts)


def _approve(cfg, capsys, store, pack, **kwargs):
    with pytest.raises(SystemExit) as exit_info:
        cmd_approve(cfg, pack, store, "inc-1", as_json=True, **kwargs)
    return exit_info.value.code, json.loads(capsys.readouterr().out)


def test_approve_from_ui_executes_and_records(cfg, capsys):
    pg, store, pack = _setup(cfg)
    code, out = _approve(cfg, capsys, store, pack, action_id=11, decision="approve", actor="Tarun", comment="ok")
    assert code == 0 and out["status"] == "APPROVED_BY_HUMAN"
    assert out["results"][0]["status"] == "DONE" and pack.executed == ["RETRY_FILE"]
    assert pg.actions[1]["state"] == EXECUTED
    assert pg.approvals[0][3:6] == ("APPROVE", "Tarun", "ok")
    assert pg.runs[-1]["status"] == "APPROVED_BY_HUMAN" and pg.runs[-1]["executed_retry_count"] == 1


def test_reject_is_recorded_and_nothing_runs(cfg, capsys):
    pg, store, pack = _setup(cfg)
    code, out = _approve(cfg, capsys, store, pack, action_id=11, decision="reject", actor="Tarun")
    assert code == 0 and out["status"] == "REJECTED_BY_HUMAN" and pack.executed == []
    assert pg.actions[1]["state"] == REJECTED_BY_HUMAN


def test_policy_recheck_blocks_approval(cfg, capsys):
    pg, store, pack = _setup(cfg, facts={**GOOD_FACTS, "destination_exists": True})
    code, out = _approve(cfg, capsys, store, pack, action_id=11, decision="approve", actor="Tarun")
    assert out["results"][0]["status"] == "BLOCKED" and pack.executed == []
    assert pg.actions[1]["state"] == BLOCKED


def test_only_pending_actions_can_be_decided(cfg, capsys):
    _, store, pack = _setup(cfg)
    code, out = _approve(cfg, capsys, store, pack, action_id=10, decision="approve", actor="Tarun")
    assert code == 3 and "not awaiting approval" in out["error"]


def test_real_pack_builds_and_reads_agent_history_from_the_store(cfg):
    """The pack must start with the shipped config.yaml (no BigQuery incidents table any more)."""
    from domains.dataflow_ingest.pack import DataflowIngestPack

    pack = DataflowIngestPack(cfg)  # GCP clients are lazy: no network here
    store = CompositeStore(None, LocalIncidentStore(cfg["state_dir"]))
    pack.attach_store(store)
    store.record({"incident_id": "old-1", "subject": "c.csv", "status": "AUTO_RESOLVED", "executed_retry_count": 1})
    tool = next(t for t in pack._audit_tools if t.name == "get_agent_history")
    summary, rows = tool.func(file_name="c.csv")
    assert rows[0]["incident_id"] == "old-1" and "retries executed: 1" in summary
