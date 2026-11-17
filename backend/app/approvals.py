"""Approvals run through Sherlock's own CLI, so the policy re-check, the executor and the agent's credentials stay
in one place (project.md §3): `python -m incident_core.runner approve --incident … --action … --json`."""

import asyncio
import json
import os

from app.config import LOADED_FROM_FILE, Settings

# One decision per action at a time (a double click must not run an action twice).
_locks: dict = {}


def build_command(settings: Settings, incident_id: str, action_id: int, decision: str, actor: str,
                  comment: str | None) -> list:
    return [str(settings.sherlock_python), "-m", "incident_core.runner", "approve", "--incident", incident_id,
            "--action", str(action_id), "--decision", decision, "--actor", actor, "--comment", comment or "",
            "--json"]  # fmt: skip


def sherlock_env() -> dict:
    """The API's environment minus what came from backend/.env: Sherlock loads its own Sherlock/.env."""
    return {k: v for k, v in os.environ.items() if k not in LOADED_FROM_FILE}


def parse_output(stdout: str, stderr: str) -> dict:
    for line in reversed(stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    tail = "\n".join(stderr.strip().splitlines()[-15:])
    return {"error": f"Sherlock returned no result. {tail or 'No output.'}"}


async def run_approval(settings: Settings, incident_id: str, action_id: int, decision: str, actor: str,
                       comment: str | None) -> tuple[int, dict]:
    """(exit code, result). Exit codes: 0 ok, 2 incident unknown, 3 action not pending, other = failure."""
    if not settings.sherlock_python.exists():
        return 1, {"error": f"Sherlock's Python not found at {settings.sherlock_python} (run `make agent-venv`)"}
    lock = _locks.setdefault(action_id, asyncio.Lock())
    async with lock:
        proc = await asyncio.create_subprocess_exec(
            *build_command(settings, incident_id, action_id, decision, actor, comment),
            cwd=str(settings.sherlock_dir), env=sherlock_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            out, err = await asyncio.wait_for(proc.communicate(), settings.approval_timeout_s)
        except TimeoutError:
            proc.kill()
            return 1, {"error": f"approval timed out after {settings.approval_timeout_s}s"}
    return proc.returncode, parse_output(out.decode(errors="replace"), err.decode(errors="replace"))
