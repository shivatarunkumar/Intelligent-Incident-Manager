"""Incident timeline (project.md §7b): what happened and when, merged from the source event, agent runs and approvals.

Pure functions over rows already in the database. The source event differs per application, so every field is optional.
"""

from datetime import datetime, timedelta, timezone

AGENT_ACTOR = "df-agent"
GCS_EPOCH = datetime(2010, 1, 1, tzinfo=timezone.utc)  # a generation before this is not a timestamp


def parse_time(value) -> datetime | None:
    if not value:
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _human(value) -> str:
    return str(value or "").replace("_", " ").lower()


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:300] if lines else ""


def _uploaded_at(file: dict, before: datetime | None) -> datetime | None:
    """GCS generations are the upload time in microseconds. Not a documented guarantee, so implausible values are dropped."""
    try:
        at = datetime.fromtimestamp(0, timezone.utc) + timedelta(microseconds=int(file.get("generation")))
    except (TypeError, ValueError, OverflowError):
        return None
    return at if GCS_EPOCH < at <= (before or datetime.now(timezone.utc)) else None


def _source_items(event: dict) -> list:
    job, file = event.get("job") or {}, event.get("file") or {}
    dataflow, orchestration = event.get("dataflow") or {}, event.get("orchestration") or {}
    items = [
        ("file_uploaded", _uploaded_at(file, parse_time(job.get("start_time"))), "File uploaded",
         file.get("original_path") or file.get("name"), None),
        ("job_registered", job.get("start_time"), "Job registered", job.get("job_name"), None),
    ]  # fmt: skip
    for task in orchestration.get("tasks") or []:
        name, state = task.get("task_id"), task.get("state")
        ended = task.get("end_date")
        detail = f"Ended: {_human(state)}" if ended else None
        items.append(("task", task.get("start_date"), f"Airflow task {name} started", detail, None))
        if state == "failed":
            items.append(("task_failed", ended, f"Airflow task {name} failed", None, "FAILED"))
    errors = [(parse_time(m.get("time")), m.get("text")) for m in dataflow.get("error_messages") or []]
    errors = sorted(((at, text) for at, text in errors if at), key=lambda e: e[0])
    if errors:
        more = f" ({len(errors)} error messages in total)" if len(errors) > 1 else ""
        items.append(("dataflow_error", errors[0][0], "First Dataflow error", _last_line(errors[0][1]) + more, "FAILED"))
    status = job.get("status") or event.get("status")
    items.append(("occurred", job.get("end_time"), f"Job {_human(status) or 'finished'}", job.get("error_code"), status))
    items.append(("raised", (event.get("raw") or {}).get("published_at"), "Incident raised",
                  "The pipeline sent the failure event to Sherlock", None))  # fmt: skip
    return items


def _start_items(agent_events: list) -> list:
    """agent_events: the intake step's start and decision rows, oldest first."""
    items, started = [], None
    for row in agent_events:
        if row["kind"] == "start":
            if started:
                items.append(("run_started", started, "Investigation started", None, None))
            started = row["ts"]
        elif started and (row.get("message") or "").startswith("already handled"):
            items.append(("duplicate", started, "Duplicate event skipped", "This incident was already handled", None))
            started = None
    if started:
        items.append(("run_started", started, "Investigation started", None, None))
    return items


def _run_items(runs: list) -> list:
    items = []
    for run in sorted(runs, key=lambda r: r["created_at"]):
        if run.get("actor") != AGENT_ACTOR:
            continue  # approvals also write a run row; they come from the approvals table
        failed = run["status"] == "ERROR"
        detail = None
        if run.get("category"):
            detail = f"Root cause: {_human(run['category'])}"
            if run.get("confidence") is not None:
                detail += f" ({run['confidence']:.0%})"
        items.append(("run_finished", run["created_at"], f"Investigation {'failed' if failed else 'finished'}", detail,
                      run["status"]))  # fmt: skip
    return items


def _approval_items(approvals: list) -> list:
    items = []
    for row in sorted(approvals, key=lambda r: r["created_at"]):
        verb = "approved" if row["decision"] == "APPROVE" else "rejected"
        detail = f"By {row['actor']}" + (f": {row['comment']}" if row.get("comment") else "")
        items.append(("decision", row["created_at"], f"{_human(row['action_type']).capitalize()} {verb}", detail,
                      row["status"]))  # fmt: skip
    return items


def build_timeline(incident: dict, runs: list, approvals: list, agent_events: list) -> list:
    """[{key, at, title, detail, status}], oldest first. Steps without a known time are left out."""
    event = (incident.get("snapshot") or {}).get("event") or {}
    items = [
        *_source_items(event),
        *_start_items(agent_events),
        *_run_items(runs),
        ("created", incident.get("created_at"), "Incident created in IIM", None, None),
        *_approval_items(approvals),
    ]
    rows = [{"key": key, "at": parse_time(at), "title": title, "detail": detail or None, "status": status}
            for key, at, title, detail, status in items]  # fmt: skip
    return sorted((r for r in rows if r["at"]), key=lambda r: r["at"])  # stable: equal times keep the order above
