"""The ADK layer: structured answers, the tool-calling agent, the evidence loop, sessions and models. No LLM, no GCP."""

import pytest

from incident_core.agents import gatherer as gatherer_module
from incident_core.agents import investigator as investigator_module
from incident_core.llm import get_llm, structured, use_tools
from incident_core.domain import ToolSpec
from incident_core.models import RootCauseOut
from incident_core.workflow import build_workflow, run_workflow, sqlite_sessions, to_mermaid

from tests.fakes import FakePack, failed_quota_payload, local_store, run_step, scripted

GOOD = RootCauseOut(category="CONFIG", summary="Missing {role}", evidence_refs=["gcp-1"], confidence=0.9).model_dump_json()


def ask(llm):
    async def fn(ctx, state):
        out = await structured(ctx, llm, RootCauseOut, 'System with {braces} and {"json": 1}', "Question")
        return {"answer": out.model_dump() if out else None}

    return run_step(fn)["answer"]


def test_structured_answer_is_validated():
    assert ask(scripted(GOOD))["category"] == "CONFIG"


def test_invalid_answer_is_retried_with_the_error():
    llm = scripted('{"category": "NONSENSE"}', GOOD)
    assert ask(llm)["category"] == "CONFIG"
    assert llm.model.prompts[0] == "Question"
    assert "Your previous answer was invalid" in llm.model.prompts[1]


def test_two_invalid_answers_fall_back():
    assert ask(scripted("not json", "still not json")) is None


def test_no_provider_skips_the_llm():
    assert ask(None) is None


def tool_run(llm, budget):
    calls = []

    async def call(name, args):
        calls.append((name, args))
        return "result"

    async def fn(ctx, state):
        spec = ToolSpec("lookup", "Looks something up.", None, {"key": {"type": "string"}})
        return {"count": await use_tools(ctx, llm, [spec], call, "system", "user", budget, role="gcp_agent")}

    return run_step(fn)["count"], calls


def test_tools_are_called_until_the_model_answers():
    count, calls = tool_run(scripted([("lookup", {"key": "a"})], "done"), budget=4)
    assert (count, calls) == (1, [("lookup", {"key": "a"})])


def test_tool_budget_is_a_hard_stop():
    """A model that never stops calling tools gets `budget` calls and no further model request."""
    llm = scripted(*[[("lookup", {"key": str(i)})] for i in range(10)])
    count, calls = tool_run(llm, budget=2)
    assert count == 2 and len(calls) == 2
    assert len(llm.model.prompts) == 2


def test_unknown_tool_does_not_break_the_run():
    count, calls = tool_run(scripted([("made_up", {})], "done"), budget=4)
    assert count == 1 and calls == [("made_up", {})]


def odd_failure():
    payload = failed_quota_payload("job-loop")
    payload["dataflow"]["error_messages"] = []
    return payload


def test_investigator_can_ask_for_more_evidence(cfg, monkeypatch):
    """investigator → both gatherers → join → log analyst → investigator, with new evidence appended."""
    more = RootCauseOut(category="UNKNOWN", summary="unclear", evidence_refs=["gcp-1"], confidence=0.4,
                        needs_more_evidence=["check CPUS quota"]).model_dump_json()  # fmt: skip
    final = RootCauseOut(category="CONFIG", summary="limit too low", evidence_refs=["gcp-1"], confidence=0.8).model_dump_json()
    investigator, gcp = scripted(more, final), scripted([("get_quota", {"metric": "CPUS"})], "done")
    monkeypatch.setattr(investigator_module, "get_llm", lambda cfg, role: investigator)
    monkeypatch.setattr(gatherer_module, "get_llm", lambda cfg, role: gcp if role == "gcp_agent" else None)
    pack = FakePack(cfg)
    pack.error_texts = ["something odd happened"]
    store = local_store(cfg)
    event = pack.event(odd_failure())
    result = run_workflow(cfg, pack, store, {"incident_id": event["incident_id"], "event": event, "force": False})

    assert result["loops"] == 1
    assert result["root_cause"]["category"] == "CONFIG"
    ids = [e["id"] for e in result["evidence"]]
    assert len(ids) == len(set(ids))
    assert any(e["kind"] == "get_quota" and "CPUS" in e["summary"] for e in result["evidence"])
    assert len([e for e in result["evidence"] if e["kind"] == "error_digest"]) == 2  # analysed again


def test_sessions_are_kept_on_disk(cfg):
    pack, store = FakePack(cfg), local_store(cfg)
    event = pack.event(failed_quota_payload("job-disk"))
    state = {"incident_id": "job-disk", "event": event, "force": True}
    for n in (1, 2):  # two incidents in one process, like agent-listen
        result = run_workflow(cfg, pack, store, state, sqlite_sessions(cfg), f"job-disk:{n}")
        assert result["root_cause"]["category"] == "TRANSIENT_INFRA"


def test_a_failing_step_raises(cfg, monkeypatch):
    pack, store = FakePack(cfg), local_store(cfg)
    monkeypatch.setattr(pack, "severity", lambda event: 1 / 0)
    event = pack.event(failed_quota_payload("job-crash"))
    with pytest.raises(ZeroDivisionError):
        run_workflow(cfg, pack, store, {"incident_id": "job-crash", "event": event, "force": False})


def test_diagram_has_the_real_steps(cfg):
    diagram = to_mermaid(build_workflow(cfg, FakePack(cfg), local_store(cfg)))
    for name in ("audit_agent", "gcp_agent", "investigator", "report_writer", "record"):
        assert f"\t{name}({name})" in diagram
    assert "investigator -. more_evidence .-> gcp_agent;" in diagram


@pytest.mark.parametrize("spec, expected", [
    ({"provider": "ollama", "model": "llama3.2"}, "ollama_chat/llama3.2"),
    ({"provider": "anthropic", "model": "claude-opus-5-6"}, "claude-opus-5-6"),
    ({"provider": "gemini", "model": "gemini-flash-latest"}, "gemini-flash-latest"),
])
def test_model_per_role(cfg, spec, expected):
    cfg["llm"] = {"default": {"provider": "none"}, "roles": {"investigator": spec}}
    assert get_llm(cfg, "investigator").name == expected
    assert get_llm(cfg, "action_planner") is None


def test_unsupported_provider_is_an_error(cfg):
    cfg["llm"] = {"default": {"provider": "nope", "model": "x"}}
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        get_llm(cfg, "investigator")
