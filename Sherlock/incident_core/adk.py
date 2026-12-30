"""Thin layer over Google ADK: turns Sherlock's step functions into workflow nodes and runs a workflow.

A step is one of
  - `def fn(state) -> dict`              code only; runs in a worker thread (GCP, database and PDF calls block)
  - `async def fn(ctx, state) -> dict`   also calls LLM agents, through incident_core.llm
Both return only the state keys they change. The state lives in the ADK session, one session per run.
"""

import asyncio
import atexit
import inspect
import json
import uuid
from typing import Any

from google.adk import Context, Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import node
from google.genai import types

from incident_core.trace import tracer

APP_NAME = "sherlock"
USER_ID = "df-agent"
APPEND_KEYS = ("evidence", "notes")  # steps return only their new items; everything else replaces the old value


def jsonable(value):
    """Plain JSON data: what the session stores is exactly what the next step reads."""
    return json.loads(json.dumps(value, default=str))


def merge(state: dict, out: dict) -> dict:
    """The state updates for a step's output (appends to evidence and notes)."""
    return {k: (state.get(k) or []) + (v or []) if k in APPEND_KEYS else v for k, v in out.items()}


def outcome(out: dict) -> str:
    """One-line summary of what a step produced, for the trace."""
    parts = []
    if out.get("evidence") is not None:
        parts.append(f"{len(out['evidence'])} evidence item(s)")
    if out.get("error_digest") is not None:
        primary = out["error_digest"].get("primary")
        parts.append(f"primary error {primary['kind'].upper()}" if primary else "no error lines found")
    if out.get("verification"):
        parts.append(f"verification {out['verification']['verdict']}")
    if out.get("root_cause"):
        rc = out["root_cause"]
        parts.append(f"root cause {rc['category']} ({rc['confidence']:.2f})")
    if out.get("plan") is not None:
        parts.append(f"plan {[a['type'] for a in out['plan']]}")
    if out.get("decisions") is not None:
        parts.append("decisions " + ", ".join(f"{d['action_type']}={d['decision']}" for d in out["decisions"]))
    if out.get("executed") is not None:
        parts.append(f"executed {[(e['action_type'], e['status']) for e in out['executed']] or 'nothing'}")
    if out.get("status"):
        parts.append(f"status {out['status']}")
    if out.get("report_paths"):
        parts.append(f"report {out['report_paths'].get('report_pdf')}")
    return "; ".join(parts) or "done"


def step(name: str, fn, route=None, parallel: bool = False):
    """A traced workflow node (start, end, duration and a one-line outcome) around a step function.

    route: `(state) -> str`, evaluated after the step's updates; selects the outgoing edge.
    parallel: the step runs beside others, so it hands its result to the join instead of writing the shared state.
    """

    async def run(ctx: Context, node_input: Any):
        state = ctx.state.to_dict()
        with tracer().span(name, f"{name} started") as span:
            out = await (fn(ctx, state) if inspect.iscoroutinefunction(fn) else asyncio.to_thread(fn, state)) or {}
            span["summary"] = outcome(out)
        out = jsonable(out)
        if parallel:
            return Event(output=out)
        updates = merge(state, out)
        ctx.state.update(updates)
        if route is None:
            return Event(output=span["summary"])
        return Event(output=span["summary"], route=route({**state, **updates}))

    return node(run, name=name, rerun_on_resume=True)  # rerun_on_resume: required to call agents with ctx.run_node


def gather_step(name: str, order: list):
    """Merges the parallel steps' results from a JoinNode into the state, in fixed order. Not traced: plumbing."""

    async def run(ctx: Context, node_input: Any):
        state = ctx.state.to_dict()
        for source in order:
            state.update(merge(state, node_input.get(source) or {}))
        ctx.state.update({k: state.get(k) or [] for k in APPEND_KEYS})
        return Event(output=f"{len(state.get('evidence') or [])} evidence item(s)")

    return node(run, name=name)


# --- running ------------------------------------------------------------------------------------------------
_loop: asyncio.Runner | None = None


def _run_sync(coro):
    """Runs on one event loop for the whole process: model clients keep connections tied to the loop they started on,
    so a new loop per incident (`asyncio.run`) would break them from the second incident on."""
    global _loop
    if _loop is None:
        _loop = asyncio.Runner()
        atexit.register(_loop.close)
    return _loop.run(coro)


async def _execute(workflow, state: dict, session_service, session_id: str) -> dict:
    key = {"app_name": APP_NAME, "user_id": USER_ID, "session_id": session_id}
    await session_service.create_session(**key, state=jsonable(state))
    runner = Runner(app_name=APP_NAME, node=workflow, session_service=session_service)
    message = types.Content(role="user", parts=[types.Part(text=f"Investigate incident {state.get('incident_id')}")])
    try:
        async for _ in runner.run_async(user_id=USER_ID, session_id=session_id, new_message=message):
            pass  # steps report through the tracer; a failing step raises here
    finally:
        await runner.close()
    return dict((await session_service.get_session(**key)).state)


def run(workflow, state: dict, session_service=None, session_id: str = None) -> dict:
    """Runs a workflow to the end and returns the final state. In-memory session unless a service is given."""
    return _run_sync(_execute(workflow, state, session_service or InMemorySessionService(),
                              session_id or uuid.uuid4().hex))  # fmt: skip
