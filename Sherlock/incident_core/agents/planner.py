"""Action planner: actions come from the playbook (+ domain code for parameters); the LLM writes the narrative.

Optional (features.generate_patches + a pipeline repo): recommends the actual code change for PROPOSE_CODE_CHANGE
(incident_core/agents/coder.py, df-agent.md §25). Nothing is ever written to the repo.
"""

import asyncio
import json
from pathlib import Path

from incident_core.agents.coder import propose_code_change
from incident_core.agents.common import event_brief
from incident_core.guard import clean_root_cause, clean_value, is_destructive
from incident_core.knowledge import Knowledge
from incident_core.llm import get_llm, structured
from incident_core.models import plan_text_model
from incident_core.trace import tracer


def _agent_vocabulary(pack) -> set:
    """The agent's own tool names and their argument names: quoted in runbooks, but not pipeline code."""
    words = set()
    for gatherer in pack.gatherers():
        for tool in gatherer.tools:
            words.add(tool.name)
            words.update((tool.args_schema or {}).keys())
    return words


class _Fill(dict):
    def __missing__(self, key):
        return "(unknown)"


def _apply_remediation(actions: list, rc: dict, context: dict) -> list:
    """Fills signature remediation templates (knowledge/signatures.yaml) into matching actions. Returns types filled."""
    remediation = (rc.get("signature") or {}).get("remediation") or {}
    filled = []
    values = _Fill({k: ("" if v is None else v) for k, v in context.items()})
    for action in actions:
        template = remediation.get(action["type"])
        if not template:
            continue
        action["description"] = " ".join(template.get("description", action["description"]).format_map(values).split())
        action["steps"] = [s.format_map(values) for s in template.get("steps", [])]
        action["remediation_source"] = f"signature:{rc['signature']['id']}"
        filled.append(action["type"])
    return filled


def make_planner_step(cfg: dict, knowledge: Knowledge, pack):
    async def step(ctx, state: dict) -> dict:
        event, rc = state["event"], state["root_cause"]
        playbook = knowledge.playbooks.get(rc["category"]) or knowledge.playbooks["UNKNOWN"]
        actions = pack.build_actions(rc["category"], event, playbook)
        notes = []
        tracer().event("action_planner", "decision",
                       f"playbook {rc['category']} → actions {[a['type'] for a in actions]}",
                       actions=[{"type": a["type"], "params": a.get("params")} for a in actions])  # fmt: skip

        # 1) Deterministic remediation from the matched signature (exact permission/resource/principal), if any.
        remediated = _apply_remediation(actions, rc, await asyncio.to_thread(pack.remediation_context, state))
        if remediated:
            tracer().event("action_planner", "note", f"deterministic remediation applied to {remediated} "
                                                     f"(signature '{(rc.get('signature') or {}).get('id')}')")  # fmt: skip

        # 2) LLM narrative only for actions without a deterministic remediation; output constrained to the plan's types.
        open_actions = [a for a in actions if a["type"] not in remediated and a["type"] != "REPORT_ONLY"]
        llm = get_llm(cfg, "action_planner") if cfg.get("planner", {}).get("llm_narrative", True) else None
        out = None
        if open_actions and llm is not None:
            safe = clean_root_cause(rc)
            out = await structured(
                ctx,
                llm,
                plan_text_model([a["type"] for a in open_actions]),
                "You are the action planner for an incident. The action TYPES are fixed; for each, write a specific "
                "description and concrete steps for a human, naming the exact error, resource and file from the facts. "
                "Never suggest deleting, dropping, truncating or overwriting data, files or resources.",
                f"Incident:\n{event_brief(event)}\n\nRoot cause: {rc['category']}: {safe.get('summary')}\n\n"
                f"Error digest:\n{safe.get('digest_text') or 'none'}\n\n"
                f"Actions (types fixed): {json.dumps(clean_value([{'type': a['type'], 'params': a.get('params', {})} for a in open_actions]))}\n\n"
                f"Runbook:\n{knowledge.runbooks(rc.get('runbooks', []), 3500)}",
                role="action_planner",
                purpose="action_narrative",
            )
        if out is not None:
            texts = {t.action_type: t for t in out.actions}
            for action in open_actions:
                text = texts.get(action["type"])
                if text:
                    if text.description and not is_destructive(text.description):
                        action["description"] = text.description
                    action["steps"] = [s for s in text.steps if not is_destructive(s)]
                    if removed := len(text.steps) - len(action["steps"]) + is_destructive(text.description):
                        tracer().event("action_planner", "guard", f"guardrail: removed {removed} destructive suggestion(s) from {action['type']}")
            tracer().event("action_planner", "note", f"LLM narrative applied to {sorted(texts)}")
        elif open_actions:
            notes.append("action_planner: no LLM narrative; used playbook descriptions")
            tracer().event("action_planner", "note", f"playbook default descriptions for {[a['type'] for a in open_actions]}")

        # 3) The actual code change for PROPOSE_CODE_CHANGE (validated edits → diff), read-only on the repo.
        root = pack.repo_root()
        coder = get_llm(cfg, "code_writer") if cfg["features"].get("generate_patches") and root else None
        for action in actions if coder is not None else []:
            if action["type"] != "PROPOSE_CODE_CHANGE":
                continue
            try:
                result = await propose_code_change(ctx, coder, Path(root), state, action,
                                                   knowledge.runbooks(rc.get("runbooks", []), 6000),
                                                   ignore=_agent_vocabulary(pack))  # fmt: skip
            except Exception as exc:
                result = {"problems": [f"code change failed: {exc}"]}
                tracer().event("action_planner", "error", f"code change failed: {exc}")
            if result.get("patch"):
                action.update(patch=result["patch"], patch_explanation=result["explanation"],
                              patch_files=result["files"])  # fmt: skip
            else:
                action["patch_problems"] = result.get("problems")
                notes.append(f"action_planner: no valid code change ({'; '.join(result.get('problems') or [])[:200]})")
        return {"plan": actions, "notes": notes}

    return step


def route_after_planning(state: dict) -> str:
    return "code_review" if any(a["type"] == "PROPOSE_CODE_CHANGE" for a in state.get("plan", [])) else "review"
