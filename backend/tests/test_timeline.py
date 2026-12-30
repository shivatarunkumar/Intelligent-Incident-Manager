"""Incident timeline: order, sources and missing data (no database needed)."""

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["IIM_API_NO_DOTENV"] = "1"

from app.timeline import build_timeline  # noqa: E402


def at(hour, minute, second=0):
    return datetime(2026, 11, 17, hour, minute, second, tzinfo=timezone.utc)


EVENT = {
    "status": "FAILED",
    "job": {"status": "FAILED", "job_name": "customer_load", "error_code": "DATAFLOW_JOB_FAILED",
            "start_time": "2026-11-17T15:56:55+00:00", "end_time": "2026-11-17T16:04:18+00:00"},
    "file": {"generation": "1794930990158739", "original_path": "gs://b/landing/c.csv"},
    "dataflow": {"error_messages": [{"time": "2026-11-17T16:02:53+00:00", "text": "second"},
                                    {"time": "2026-11-17T16:02:52+00:00", "text": "Traceback\n  x\nUnicodeDecodeError: bad\n"}]},
    # Airflow writes a space instead of "T"; the order must not depend on that.
    "orchestration": {"tasks": [
        {"task_id": "run_dataflow", "state": "failed", "start_date": "2026-11-17 15:57:02+00:00",
         "end_date": "2026-11-17 16:04:06+00:00"},
        {"task_id": "finalize", "state": "running", "start_date": "2026-11-17 16:04:08+00:00", "end_date": None}]},
    "raw": {"published_at": "2026-11-17T16:04:27+00:00"},
}  # fmt: skip


def test_full_timeline_in_order():
    created = at(16, 6)
    runs = [
        {"created_at": at(17, 0), "status": "APPROVED_BY_HUMAN", "actor": "Tarun", "category": "CODE_BUG"},
        {"created_at": created, "status": "AWAITING_HUMAN", "actor": "df-agent", "category": "CODE_BUG", "confidence": 0.9},
    ]
    approvals = [{"created_at": at(17, 0), "decision": "APPROVE", "action_type": "RETRY_FILE", "actor": "Tarun",
                  "comment": "ok", "status": "DONE"}]  # fmt: skip
    events = [
        {"ts": at(16, 4, 30), "kind": "start", "message": "intake started"},
        {"ts": at(16, 4, 31), "kind": "decision", "message": "incident confirmed, severity SEV2"},
        {"ts": at(16, 7), "kind": "start", "message": "intake started"},
        {"ts": at(16, 7, 1), "kind": "decision", "message": "already handled earlier - skipping"},
    ]
    rows = build_timeline({"created_at": created, "snapshot": {"event": EVENT}}, runs, approvals, events)
    assert [r["key"] for r in rows] == [
        "file_uploaded", "job_registered", "task", "dataflow_error", "task_failed", "task", "occurred", "raised",
        "run_started", "run_finished", "created", "duplicate", "decision"]  # fmt: skip
    by_key = {r["key"]: r for r in rows}
    assert by_key["dataflow_error"]["detail"] == "UnicodeDecodeError: bad (2 error messages in total)"
    assert by_key["run_finished"]["detail"] == "Root cause: code bug (90%)"
    assert by_key["decision"]["title"] == "Retry file approved" and by_key["decision"]["detail"] == "By Tarun: ok"


def test_incident_without_snapshot():
    runs = [{"created_at": at(16, 6), "status": "ERROR", "actor": "df-agent", "category": None}]
    rows = build_timeline({"created_at": at(16, 6), "snapshot": None}, runs, [], [])
    assert [r["title"] for r in rows] == ["Investigation failed", "Incident created in IIM"]


def test_bad_values_are_left_out():
    event = {"file": {"generation": "123"}, "job": {"start_time": "not a time"}}
    rows = build_timeline({"created_at": at(16, 6), "snapshot": {"event": event}}, [], [], [])
    assert [r["key"] for r in rows] == ["created"]
