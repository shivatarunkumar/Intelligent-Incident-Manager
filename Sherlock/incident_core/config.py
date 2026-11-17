import os
import re
from pathlib import Path

import yaml

AGENT_ROOT = Path(__file__).resolve().parent.parent
_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _expand(value):
    if isinstance(value, str):
        return _VAR.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def load_env(path=None) -> None:
    """Loads Sherlock/.env (KEY=value lines, # comments; no quotes or `export`) into os.environ.
    Variables already set in the environment win, so a shell `export` or CI value overrides the file."""
    env_file = Path(path or AGENT_ROOT / ".env")
    if os.environ.get("SHERLOCK_NO_DOTENV") or not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def load_config(path=None) -> dict:
    """Loads config.yaml with ${VAR:-default} expansion (after Sherlock/.env); relative dirs resolve against the
    agent root (Sherlock/)."""
    load_env()
    cfg = _expand(yaml.safe_load(Path(path or AGENT_ROOT / "config.yaml").read_text()))
    for key in ("knowledge_dir", "state_dir"):
        cfg[key] = _resolve(cfg[key])
    # ACTIONS_PATH: a local folder, or gs://bucket/prefix (files are staged locally, then uploaded; see artifacts.py).
    actions = str(cfg["actions_dir"]).strip()
    if actions.startswith("gs://"):
        cfg["actions_uri"] = actions.rstrip("/")
        cfg["actions_dir"] = str(Path(cfg["state_dir"]) / "actions-staging")
    else:
        cfg["actions_dir"] = cfg["actions_uri"] = _resolve(actions)
    return cfg


def _resolve(value: str) -> str:
    p = Path(value).expanduser()
    return str(p if p.is_absolute() else AGENT_ROOT / p)
