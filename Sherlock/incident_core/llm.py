"""LLM agents on Google ADK: the model per agent role, structured answers, and the tool-calling agent."""

import logging
import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmResponse
from google.adk.tools import BaseTool
from google.genai import types

from incident_core.guard import UNTRUSTED_NOTE, GuardBlocked, GuardedModel, unknown_names
from incident_core.trace import tracer

log = logging.getLogger(__name__)

PROVIDERS = ("ollama", "anthropic", "gemini", "none")


@dataclass
class AgentModel:
    """The ADK model for a role, plus its generation settings."""

    model: BaseLlm
    config: types.GenerateContentConfig = field(default_factory=types.GenerateContentConfig)
    hosted: bool | None = None  # does the prompt leave this machine/network? (for the audit)

    @property
    def name(self) -> str:
        return self.model.model


def role_spec(cfg: dict, role: str) -> dict:
    spec = dict(cfg["llm"]["default"])
    override = cfg["llm"].get("roles", {}).get(role) or {}
    if override.get("provider") not in (None, spec.get("provider")):
        spec = {}  # another provider: the default's base_url and temperature don't apply to it
    spec.update(override)
    return spec


def get_llm(cfg: dict, role: str) -> AgentModel | None:
    """The role's model, or None in rules-only mode (provider: none)."""
    spec = role_spec(cfg, role)
    provider, temperature = spec.get("provider", "none"), spec.get("temperature")
    if provider == "none":
        return None
    if provider == "ollama":
        # Must be set before litellm is imported: use its bundled price list instead of downloading one.
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        from google.adk.models.lite_llm import LiteLlm

        base_url = spec.get("base_url") or "http://localhost:11434"
        os.environ.setdefault("OLLAMA_API_BASE", base_url)  # litellm reads it for calls that ignore api_base
        model = LiteLlm(model=f"ollama_chat/{spec['model']}", api_base=base_url)
        # Ollama runs models named "...-cloud" on its own servers.
        hosted = str(spec["model"]).endswith("cloud") or urlparse(base_url).hostname not in ("localhost", "127.0.0.1", "::1")
        return AgentModel(model, types.GenerateContentConfig(temperature=temperature if temperature is not None else 0), hosted)
    if provider == "anthropic":
        from google.adk.models.anthropic_llm import AnthropicLlm

        # No temperature: current Claude models don't accept it.
        return AgentModel(AnthropicLlm(model=spec["model"], max_tokens=spec.get("max_tokens", 4096)), hosted=True)
    if provider == "gemini":
        from google.adk.models import Gemini

        return AgentModel(Gemini(model=spec["model"]), types.GenerateContentConfig(temperature=temperature), True)
    raise ValueError(f"Unsupported LLM provider '{provider}' for role {role} (use one of {', '.join(PROVIDERS)})")


def llm_label(cfg: dict, role: str) -> str:
    spec = role_spec(cfg, role)
    return f"{spec.get('provider')}:{spec.get('model', '-')}"


def _guarded(llm: AgentModel, role: str, purpose: str, code: bool = False, trusted=()) -> GuardedModel:
    return GuardedModel(model=llm.name, inner=llm.model, hosted=llm.hosted, role=role, purpose=purpose, code=code,
                        trusted=frozenset(trusted))  # fmt: skip


def _agent(llm: AgentModel, model: GuardedModel, role: str, system: str, **kwargs) -> LlmAgent:
    """One-shot agent: it sees its instruction and input only, never the other agents' messages.

    The only place that creates an LlmAgent. It takes a GuardedModel, so no call skips the guardrails (df-agent.md §27)."""
    return LlmAgent(
        name=f"{role}_llm",
        model=model,
        # A callable is used as-is; ADK would treat {braces} in a plain string as state placeholders.
        instruction=lambda _ctx: system + UNTRUSTED_NOTE,
        generate_content_config=llm.config,
        include_contents="none",
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
        **kwargs,
    )


def _reason(exc: Exception) -> Exception:
    """The real error behind ADK's "Dynamic node ... failed" wrapper."""
    return getattr(exc, "error", None) or exc


async def structured(ctx, llm: AgentModel | None, schema, system: str, user: str, retries: int = 1, role: str = "llm",
                     purpose: str = None, code: bool = False, trusted=()):  # fmt: skip
    """Runs an LlmAgent whose answer must match `schema`; one retry with the validation error. None on failure.

    Every attempt is traced (role, purpose, model, duration, valid/invalid, prompt + response saved).
    code / trusted: see GuardedModel.
    """
    purpose = purpose or schema.__name__
    if llm is None:
        tracer().event(role, "llm", f"LLM skipped for {purpose} (provider: none)")
        return None

    failures = []  # model errors that ADK reports in the response instead of raising

    def after_model(callback_context, llm_response):
        if llm_response.error_code or llm_response.error_message:
            failures.append(f"{llm_response.error_code}: {llm_response.error_message}")

    prompt = user
    for attempt in range(1, retries + 2):
        failures.clear()
        t0 = time.monotonic()
        model = _guarded(llm, role, purpose, code, trusted)
        try:
            agent = _agent(llm, model, role, system, output_schema=schema, after_model_callback=after_model)
            answer = await ctx.run_node(agent, node_input=prompt)
            if answer is None:
                raise ValueError(failures[-1] if failures else "empty answer")
            out = schema.model_validate(answer)
            tracer().llm_call(role, purpose, llm.name, system, model.sent, out.model_dump(), None, time.monotonic() - t0, attempt)
            if not code and (names := unknown_names(out.model_dump_json(), system + prompt)):
                tracer().event(role, "guard", f"guardrail: the answer names {', '.join(names)}, which the prompt doesn't contain")
            return out
        except Exception as exc:  # model or validation error: tell the model and retry
            reason = _reason(exc)
            tracer().llm_call(role, purpose, llm.name, system, model.sent, None, reason, time.monotonic() - t0, attempt)
            if isinstance(reason, GuardBlocked):  # the same prompt would be blocked again
                return None
            prompt = (f"{user}\n\nYour previous answer was invalid ({reason}). "
                      "Reply again with JSON matching the schema exactly.")  # fmt: skip
    tracer().event(role, "note", f"LLM gave no valid {purpose} after {retries + 1} attempts; falling back", level=logging.WARNING)
    return None


# --- tool calling -------------------------------------------------------------------------------------------
class SpecTool(BaseTool):
    """A domain ToolSpec as an ADK tool. `call(name, args) -> str` runs it and records the evidence."""

    def __init__(self, spec, call):
        super().__init__(name=spec.name, description=spec.description or spec.name)
        self._spec, self._call = spec, call

    def _get_declaration(self) -> types.FunctionDeclaration:
        props, required = {}, []
        for arg, meta in self._spec.args_schema.items():
            props[arg] = {"type": meta.get("type", "string"), "description": meta.get("description", "")}
            if meta.get("required", True):
                required.append(arg)
        return types.FunctionDeclaration(
            name=self.name, description=self.description,
            parameters_json_schema={"type": "object", "properties": props, "required": required})  # fmt: skip

    async def run_async(self, *, args: dict, tool_context) -> dict:
        return {"result": await self._call(self.name, args)}


async def use_tools(ctx, llm: AgentModel, specs: list, call, system: str, user: str, budget: int, role: str,
                    purpose: str = "choose_tools") -> int:  # fmt: skip
    """Lets an LlmAgent call read-only tools, at most `budget` times (a hard stop, whatever the model wants).

    Returns the number of tool calls. Raises if the model fails.
    """
    calls = 0
    stopped = False
    failures = []
    started = time.monotonic()

    def before_model(callback_context, llm_request):
        nonlocal started, stopped
        started = time.monotonic()
        if calls >= budget:  # budget used: end the run without another model call
            stopped = True
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Tool budget used.")]))
        return None

    def after_model(callback_context, llm_response):
        if stopped:
            return
        if llm_response.error_code or llm_response.error_message:
            failures.append(f"{llm_response.error_code}: {llm_response.error_message}")
        parts = (llm_response.content.parts if llm_response.content else None) or []
        chosen = [f"{p.function_call.name}({fmt_args(p.function_call.args or {})})" for p in parts if p.function_call]
        tracer().llm_call(role, purpose, llm.name, system, model.sent[:4000], {"tool_calls": chosen},
                          failures[-1] if failures else None, time.monotonic() - started, 1)  # fmt: skip

    def before_tool(tool, args, tool_context):
        nonlocal calls
        if calls >= budget:
            return {"error": "tool budget used"}
        calls += 1
        return None

    async def on_tool_error(tool, args, tool_context, error):  # includes tools that don't exist
        return {"error": await call(tool.name, args)} if tool.name not in known else {"error": str(error)}

    known = {s.name for s in specs}
    model = _guarded(llm, role, purpose)
    agent = _agent(llm, model, role, system, tools=[SpecTool(s, call) for s in specs], before_model_callback=before_model,
                   after_model_callback=after_model, before_tool_callback=before_tool,
                   on_tool_error_callback=on_tool_error)  # fmt: skip
    try:
        await ctx.run_node(agent, node_input=user)
    except Exception as exc:
        raise _reason(exc) from exc
    if failures:
        raise RuntimeError(failures[-1])
    return calls


def fmt_args(kwargs: dict) -> str:
    return ", ".join(f"{k}={str(v)[:40]}" for k, v in kwargs.items())
