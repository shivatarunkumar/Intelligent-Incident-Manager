"""Generic evidence-gathering agent (used for the audit agent and the GCP agent).

1. Always runs the domain's default lookups (deterministic: reliable even with a small model).
2. Lets the LLM choose up to N extra read-only lookups (tool calling), guided by investigator requests.
3. Asks the LLM for a short summary. Every step degrades gracefully if the LLM is absent or fails.
Every tool call and LLM call is traced (incident_core.trace).
"""

import asyncio
import json
import logging
import time

from incident_core.agents.common import event_brief, evidence_text
from incident_core.domain import Gatherer
from incident_core.guard import clean_text, clean_value, foreign_args
from incident_core.llm import fmt_args, get_llm, structured, use_tools
from incident_core.models import GathererSummaryOut, evidence
from incident_core.trace import tracer


def make_gatherer_step(gatherer: Gatherer, cfg: dict):
    tools = {t.name: t for t in gatherer.tools}
    limits = cfg["limits"]

    def run_tool(name: str, kwargs: dict, idx: int, chosen_by: str) -> dict:
        spec = tools.get(name)
        t0 = time.monotonic()
        if spec is None:
            tracer().event(gatherer.name, "tool", f"{chosen_by} asked for unknown tool {name}", level=logging.WARNING)
            return evidence(gatherer.source, idx, "error", f"unknown tool {name}", {"args": kwargs})
        try:
            summary, data = spec.func(**kwargs)
            item = evidence(gatherer.source, idx, name, summary, data, limits["evidence_item_max_chars"])
            item["signal"] = spec.signal
            kind = "signal" if spec.signal else "context"
            tracer().event(gatherer.name, "tool", f"{name}({fmt_args(kwargs)}) [{chosen_by}, {kind}] → {item['id']}: {summary[:160]}",
                           time.monotonic() - t0, tool=name, args=kwargs, evidence_id=item["id"])  # fmt: skip
            return item
        except Exception as exc:  # tool failures are evidence too (e.g. permission problems)
            tracer().event(gatherer.name, "tool", f"{name}({fmt_args(kwargs)}) [{chosen_by}] FAILED: {exc}",
                           time.monotonic() - t0, level=logging.WARNING, tool=name, args=kwargs)  # fmt: skip
            return evidence(gatherer.source, idx, "error", f"{name}({kwargs}) failed: {exc}", {})

    async def step(ctx, state: dict) -> dict:
        event = state["event"]
        prior = [e for e in state.get("evidence", []) if e["source"] == gatherer.source]
        first_round = not prior
        items, done = [], set()
        one_at_a_time = asyncio.Lock()  # a model may ask for several tools at once; evidence ids stay in order

        async def add(name, kwargs, chosen_by):
            key = (name, json.dumps(kwargs, sort_keys=True, default=str))
            if key in done:
                tracer().event(gatherer.name, "tool", f"skipped duplicate call {name}({fmt_args(kwargs)})")
                return None
            done.add(key)
            async with one_at_a_time:
                item = await asyncio.to_thread(run_tool, name, kwargs, len(prior) + len(items) + 1, chosen_by)
                items.append(item)
            return item

        async def call(name, kwargs) -> str:
            """A tool call chosen by the LLM; returns what the LLM sees."""
            if foreign := foreign_args(kwargs, event, state.get("evidence", []) + items):
                tracer().event(gatherer.name, "guard", f"guardrail: {name} refused, {', '.join(foreign)} is not part of this incident")
                return f"refused: {', '.join(foreign)} must be a value from this incident's evidence"
            item = await add(name, kwargs, "llm")
            if item is None:
                return "duplicate call skipped"
            return f"{clean_text(item['summary'])}\n{json.dumps(clean_value(item['data']), default=str)[:2000]}"

        if first_round:
            for name, kwargs in gatherer.default_calls(event):
                await add(name, kwargs, "default")

        settings = cfg.get("gatherers", {})
        llm = get_llm(cfg, gatherer.name)
        requests = state.get("evidence_requests") or []
        notes = []
        budget = limits["gatherer_extra_tool_calls"]
        # "on_request": the LLM picks extra tools only for specific investigator requests (default; the default
        # lookups already cover the standard evidence). "always": also on the first round. "never": deterministic only.
        mode = settings.get("llm_tool_selection", "on_request")
        use_llm_tools = llm is not None and budget > 0 and (
            (mode == "always" and (requests or first_round)) or (mode == "on_request" and requests))  # fmt: skip
        if use_llm_tools:
            if requests:
                tracer().event(gatherer.name, "note", f"investigator requested: {requests}")
            try:
                calls = await use_tools(
                    ctx, llm, gatherer.tools, call,
                    f"You are the {gatherer.name}. {gatherer.role_description} "
                    f"You may call at most {budget} more read-only tools to fill gaps. "
                    "If the evidence below is already sufficient, call no tools.",
                    f"Incident:\n{event_brief(event)}\n\nRequests from the investigator: {requests or 'none'}\n\n"
                    f"Evidence so far:\n{evidence_text(prior + items, 4000, include_data=False)}",
                    budget, role=gatherer.name)  # fmt: skip
                if not calls:
                    tracer().event(gatherer.name, "note", "LLM chose no extra lookups (evidence sufficient)")
            except Exception as exc:
                notes.append(f"{gatherer.name}: LLM tool loop failed ({exc}); used default lookups only")
                tracer().event(gatherer.name, "error", f"LLM tool loop failed: {exc}", level=logging.WARNING)

        summary = None if not settings.get("llm_summary", False) else await structured(
            ctx,
            llm,
            GathererSummaryOut,
            f"You are the {gatherer.name}. Summarise evidence for an incident investigator. Be factual; cite ids.",
            f"Incident:\n{event_brief(event)}\n\nEvidence:\n{evidence_text(prior + items, limits['prompt_evidence_max_chars'])}",
            role=gatherer.name,
            purpose="summarise_evidence",
        )
        if summary is not None:
            items.append(evidence(gatherer.source, len(prior) + len(items) + 1, "summary", summary.summary, {}))
            tracer().event(gatherer.name, "note", f"summary: {summary.summary[:200]}")
        elif llm is not None and settings.get("llm_summary", False):
            notes.append(f"{gatherer.name}: LLM summary unavailable")
        return {"evidence": items, "notes": notes}

    return step
