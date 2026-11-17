"""API helpers that need no database: file access rules and the Sherlock approval command."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["IIM_API_NO_DOTENV"] = "1"

from app import approvals, artifacts  # noqa: E402
from app.config import Settings  # noqa: E402


def test_only_known_files_are_readable(tmp_path):
    (tmp_path / "details").mkdir()
    (tmp_path / "details" / "report.md").write_text("# report")
    (tmp_path / "change.md").write_text("# change")
    assert artifacts.read_local(str(tmp_path), "report.md") == b"# report"
    assert artifacts.read_local(str(tmp_path), "change.md") == b"# change"
    assert artifacts.read_local(str(tmp_path), "trace.md") is None
    assert "../../etc/passwd" not in artifacts.FILES and "state.json" not in artifacts.FILES
    assert artifacts.media_type("proposed.patch").startswith("text/x-diff")


def test_older_flat_layout_still_readable(tmp_path):
    (tmp_path / "report.md").write_text("flat")
    assert artifacts.read_local(str(tmp_path), "report.md") == b"flat"


def test_approval_command_and_env(monkeypatch):
    settings = Settings(database_url="postgresql://x", sherlock_dir=Path("/s"), sherlock_python=Path("/s/py"))
    cmd = approvals.build_command(settings, "inc-1", 7, "approve", "Tarun", None)
    assert cmd[:4] == ["/s/py", "-m", "incident_core.runner", "approve"]
    assert cmd[cmd.index("--action") + 1] == "7" and cmd[-1] == "--json"
    monkeypatch.setenv("DATABASE_URL", "postgresql://api")
    monkeypatch.setattr(approvals, "LOADED_FROM_FILE", {"DATABASE_URL"})
    assert "DATABASE_URL" not in approvals.sherlock_env()  # Sherlock uses its own Sherlock/.env


def test_parse_output_takes_last_json_line():
    assert approvals.parse_output('noise\n{"status": "APPROVED_BY_HUMAN"}\n', "") == {"status": "APPROVED_BY_HUMAN"}
    assert "Sherlock returned no result" in approvals.parse_output("", "Traceback: boom")["error"]
