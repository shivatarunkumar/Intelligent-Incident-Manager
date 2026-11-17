"""Settings from backend/.env (KEY=value lines; shell variables win)."""

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

API_ROOT = Path(__file__).resolve().parent.parent  # backend/

# Keys that came from backend/.env: not passed on to Sherlock, which reads its own Sherlock/.env.
LOADED_FROM_FILE: set = set()


def load_env(path: Path = API_ROOT / ".env") -> None:
    if os.environ.get("IIM_API_NO_DOTENV") or not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key not in os.environ:
            os.environ[key] = value
            LOADED_FROM_FILE.add(key)


def _resolve(value: str) -> Path:
    p = Path(value).expanduser()
    return (p if p.is_absolute() else API_ROOT / p).resolve()


@dataclass(frozen=True)
class Settings:
    database_url: str
    sherlock_dir: Path
    sherlock_python: Path
    cors_origins: list = field(default_factory=list)
    approval_timeout_s: int = 300


@lru_cache
def get_settings() -> Settings:
    load_env()
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise RuntimeError("DATABASE_URL is not set: copy backend/.env.example to backend/.env")
    sherlock = _resolve(os.environ.get("SHERLOCK_DIR", "../Sherlock"))
    python = os.environ.get("SHERLOCK_PYTHON") or str(sherlock / ".venv-agent" / "bin" / "python")
    origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
    return Settings(database_url=url, sherlock_dir=sherlock, sherlock_python=_resolve(python), cors_origins=origins,
                    approval_timeout_s=int(os.environ.get("APPROVAL_TIMEOUT_S", "300")))  # fmt: skip
