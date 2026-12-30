"""CLI: listen | once | replay | approve | knowledge-check.

  python -m incident_core.runner listen            # long-running, one incident at a time
  python -m incident_core.runner once              # at most one pending event
  python -m incident_core.runner replay --ref JOB  # rebuild the event from the audit tables and run the workflow
  python -m incident_core.runner approve --incident JOB                       # interactive y/N per pending action
  python -m incident_core.runner approve --incident JOB --action 12 --decision approve --actor "Tarun" --json
  python -m incident_core.runner knowledge-check
"""

import argparse
import getpass
import importlib
import json
import logging
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from incident_core import artifacts
from incident_core.config import load_config
from incident_core.db import Database
from incident_core.events import IDLE, INVESTIGATING, LiveEvents
from incident_core.knowledge import Knowledge
from incident_core.models import NEEDS_HUMAN
from incident_core.policy import PolicyEngine
from incident_core.report.writer import detail_file, details_dir
from incident_core.store import (BLOCKED, EXECUTED, FAILED, REJECTED_BY_HUMAN, CompositeStore, LocalIncidentStore,
                                 PostgresIncidentStore)
from incident_core.trace import end_trace, set_event_sink, set_guard_sink, start_trace
from incident_core.workflow import build_workflow, run_workflow, sqlite_sessions, to_mermaid

log = logging.getLogger("df-agent")


def load_pack(cfg: dict):
    module = importlib.import_module(f"domains.{cfg['domain']}.pack")
    return module.create_pack(cfg)


def make_store(cfg: dict, pack):
    """Postgres (IIM database) when DATABASE_URL is set, always mirrored to the local JSONL log."""
    primary = None
    if cfg.get("database_url"):
        primary = PostgresIncidentStore(Database(cfg["database_url"]), cfg["app"]["id"], cfg["app"]["name"])
        try:
            primary.register()
            log.info("reporting to IIM as application %s (%s)", cfg["app"]["id"], cfg["app"]["name"])
        except Exception as exc:
            log.error("IIM database unreachable (%s); incidents are kept in the local log until it is back", exc)
    else:
        log.warning("DATABASE_URL is not set: incidents are kept in the local log only and won't appear in the UI")
    store = CompositeStore(primary, LocalIncidentStore(cfg["state_dir"]))
    if hasattr(pack, "attach_store"):
        pack.attach_store(store)
    return store


def start_live(cfg: dict):
    """Live monitor feed (agent_events + agent_status); None without a database."""
    if not cfg.get("database_url"):
        return None
    live = LiveEvents(Database(cfg["database_url"]), cfg["app"]["id"]).start(cfg.get("live_events_retention_days", 30))
    set_event_sink(live.emit)
    set_guard_sink(live.llm_call)
    return live


def stop_live(live) -> None:
    if live is not None:
        set_event_sink(None)
        set_guard_sink(None)
        live.stop()


def run_incident(cfg, pack, store, event: dict, force: bool = False, live=None) -> dict:
    incident_id = event["incident_id"]
    if live is not None:
        live.status(INVESTIGATING, incident_id)
    session_id = f"{incident_id}:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
    trace = start_trace(incident_id, str(details_dir(cfg, incident_id)), cfg["logging"].get("save_llm_io", True))
    log.info("=" * 100)
    log.info("INCIDENT %s | %s | trace: %s", incident_id, event.get("title"), trace.path)
    log.info("=" * 100)
    started = time.monotonic()
    try:
        result = run_workflow(cfg, pack, store, {"incident_id": incident_id, "event": event, "force": force},
                              session_service=sqlite_sessions(cfg), session_id=session_id)  # fmt: skip
        rc = result.get("root_cause") or {}
        executed = [f"{e['action_type']}:{e['status']}" for e in result.get("executed") or []]
        log.info("-" * 100)
        log.info("RESULT %s | status %s | root cause %s (%s) | executed %s | %d LLM call(s) | %.1fs",
                 incident_id[:8], result.get("status"), rc.get("category", "-"),
                 f"{rc['confidence']:.2f}" if rc.get("confidence") is not None else "-", executed or "nothing",
                 trace.llm_calls, time.monotonic() - started)  # fmt: skip
        if result.get("report_paths"):
            log.info("REPORT %s", result["report_paths"]["report_pdf"])
            log.info("CHANGE %s", result["report_paths"]["change_md"])
        log.info("-" * 100)
        return result
    finally:
        end_trace()
        try:
            artifacts.publish(cfg, incident_id, pack.storage_credentials() if artifacts.is_gcs(cfg) else None)
        except Exception as exc:
            log.error("could not upload incident files to %s (kept in %s): %s", cfg.get("actions_uri"),
                      cfg["actions_dir"], exc)  # fmt: skip
        if live is not None:
            live.status(IDLE)


def record_error(cfg, store, event: dict, exc: Exception):
    store.record({"incident_id": event.get("incident_id", "unknown"), "subject": event.get("subject"),
                  "event_status": event.get("status"), "status": "ERROR", "root_cause": f"agent error: {exc}",
                  "actor": "df-agent"})  # fmt: skip


def cmd_pull(cfg, pack, store, once: bool, live=None):
    from google.api_core.exceptions import DeadlineExceeded
    from google.cloud import pubsub_v1

    subscriber = pack.subscriber() if hasattr(pack, "subscriber") else pubsub_v1.SubscriberClient()
    sub = subscriber.subscription_path(cfg["gcp"]["project"], cfg["gcp"]["error_subscription"])
    log.info("listening on %s (Ctrl-C to stop)", sub)
    while True:
        try:
            response = subscriber.pull(request={"subscription": sub, "max_messages": 1}, timeout=30)
        except DeadlineExceeded:
            response = None
        if response is None or not response.received_messages:
            if once:
                log.info("no pending error events")
                return
            continue
        received = response.received_messages[0]
        # Keep the lease while the agents work (max 600 s); duplicates are deduped via the incident store.
        subscriber.modify_ack_deadline(request={"subscription": sub, "ack_ids": [received.ack_id], "ack_deadline_seconds": 600})
        message = received.message
        try:
            payload = json.loads(message.data.decode("utf-8"))
            event = pack.parse_event(payload, dict(message.attributes))
        except Exception as exc:  # poison message: keep a copy, ack so it doesn't loop forever
            bad = Path(cfg["actions_dir"]) / "_unparseable"
            bad.mkdir(parents=True, exist_ok=True)
            (bad / f"{message.message_id}.json").write_bytes(message.data)
            log.error("unparseable event %s saved to %s: %s", message.message_id, bad, exc)
            subscriber.acknowledge(request={"subscription": sub, "ack_ids": [received.ack_id]})
            continue
        try:
            run_incident(cfg, pack, store, event, live=live)
            subscriber.acknowledge(request={"subscription": sub, "ack_ids": [received.ack_id]})
        except Exception as exc:
            log.exception("incident %s failed; message will be redelivered", event["incident_id"])
            record_error(cfg, store, event, exc)
            subscriber.modify_ack_deadline(request={"subscription": sub, "ack_ids": [received.ack_id], "ack_deadline_seconds": 120})
            time.sleep(5)
        if once:
            return


def cmd_replay(cfg, pack, store, ref: str, live=None):
    run_incident(cfg, pack, store, pack.event_from_reference(ref), force=True, live=live)


def _load_for_approval(cfg, store, incident_id: str):
    """(snapshot, pending [(db_action_row|None, action, decision)], postgres store|None).
    The database is the source when it knows the incident (works with gs:// report files); else details/state.json."""
    pg = store.primary if isinstance(store.primary, PostgresIncidentStore) else None
    incident = pg.get_incident(incident_id) if pg else None
    if incident and incident.get("snapshot"):
        snapshot = incident["snapshot"]
        pending = [(row, snapshot["plan"][row["seq"]], snapshot["decisions"][row["seq"]])
                   for row in pg.pending_actions(incident_id)]  # fmt: skip
        return snapshot, pending, pg
    path = detail_file(cfg, incident_id, "state.json")
    if not path.exists():
        return None, [], pg
    snapshot = json.loads(path.read_text())
    pending = [(None, a, d) for a, d in zip(snapshot["plan"], snapshot["decisions"]) if d["decision"] == NEEDS_HUMAN]
    return snapshot, pending, None


def cmd_approve(cfg, pack, store, incident_id: str, assume_yes: bool = False, action_id: int = None,
                decision: str = None, actor: str = None, comment: str = "", as_json: bool = False):
    """Human decision on pending actions. Interactive (y/N per action) by default; the IIM API calls it with
    --action/--decision/--actor/--json. The policy is re-checked with fresh facts before anything executes."""

    def finish(payload: dict, code: int = 0):
        if as_json:
            print(json.dumps(payload, default=str))
        elif payload.get("error"):
            print(payload["error"])
        sys.exit(code)

    snapshot, pending, pg = _load_for_approval(cfg, store, incident_id)
    if snapshot is None:
        finish({"incident_id": incident_id, "error": f"No incident snapshot for {incident_id}"}, 2)
    if action_id is not None:
        pending = [p for p in pending if p[0] is not None and p[0]["id"] == action_id]
        if not pending:
            finish({"incident_id": incident_id, "error": f"Action {action_id} is not awaiting approval"}, 3)
    if not pending:
        finish({"incident_id": incident_id, "error": "Nothing awaiting approval for this incident."}, 0)

    engine = PolicyEngine(Knowledge(cfg["knowledge_dir"]).policies, pack.config_values())
    actor = actor or getpass.getuser()
    results = []
    for row, action, policy_decision in pending:
        facts = pack.policy_facts(action, snapshot["event"], snapshot["root_cause"])
        blockers = engine.recheck_for_human(action, facts)
        if not as_json:
            print(f"\n{action['type']}  params={json.dumps(action.get('params', {}))}\n  {action.get('description', '')}")
            print(f"  agent decision: {'; '.join(policy_decision['reasons'])}")
        if decision is None:  # interactive
            if blockers:
                print(f"  BLOCKED by policy now: {'; '.join(blockers)}")
                continue
            if not assume_yes and input("  Execute? [y/N] ").strip().lower() != "y":
                print("  skipped")
                continue
        choice = decision or "approve"
        record = {"action_id": row["id"] if row else None, "action_type": action["type"],
                  "params": action.get("params", {}), "decision": choice.upper(), "actor": actor,
                  "comment": comment or None, "at": datetime.now(timezone.utc).isoformat()}  # fmt: skip
        if choice == "reject":
            record.update(status="REJECTED", result={"reason": comment or "rejected by a person"})
            state = REJECTED_BY_HUMAN
        elif blockers:
            record.update(status="BLOCKED", result={"blockers": blockers})
            state = BLOCKED
        else:
            try:
                record.update(status="DONE", result=pack.execute(action, incident_id))
            except Exception as exc:
                record.update(status="FAILED", result={"error": str(exc)})
            state = EXECUTED if record["status"] == "DONE" else FAILED
        if not as_json:
            print(f"  {record['status']}: {record['result']}")
        if pg is not None and row is not None:
            pg.resolve_action(row["id"], state, record["result"])
            pg.add_approval(incident_id, row["id"], action["type"], record["decision"], actor, comment,
                            record["status"], record["result"])  # fmt: skip
        results.append(record)

    executed = [r for r in results if r["status"] in ("DONE", "FAILED")]
    status = snapshot.get("status")
    if executed:
        status = "APPROVED_BY_HUMAN"
    elif results and all(r["status"] == "REJECTED" for r in results) and not (pg and pg.pending_actions(incident_id)):
        status = "REJECTED_BY_HUMAN"
    if results:
        path = detail_file(cfg, incident_id, "state.json")
        if path.exists():  # local report files: keep state.json and review.md in step, as before
            local = json.loads(path.read_text())
            local.setdefault("approvals", []).extend(results)
            path.write_text(json.dumps(local, indent=2, default=str))
            with (path.parent / "review.md").open("a") as f:
                for e in results:
                    f.write(f"- Human decision by {actor}: {e['decision']} {e['action_type']} → {e['status']} {e['result']}\n")
        store.record({
            "incident_id": incident_id,
            "subject": snapshot["event"].get("subject"),
            "event_status": snapshot["event"].get("status"),
            "status": status,
            "category": snapshot["root_cause"].get("category"),
            "executed_actions": executed,
            "executed_retry_count": sum(1 for e in executed if e["action_type"] == "RETRY_FILE" and e["status"] == "DONE"),
            "actor": actor,
        })  # fmt: skip
    finish({"incident_id": incident_id, "status": status, "results": results})


def cmd_knowledge_check(cfg) -> int:
    """Every signature runbook and every runbook hint the pack can emit must exist."""
    knowledge = Knowledge(cfg["knowledge_dir"])
    keys = set(knowledge.runbook_keys())
    problems = [f"signature {s['id']} → missing runbook {s['runbook']}" for s in knowledge.signatures
                if s.get("runbook") and s["runbook"] not in keys]  # fmt: skip
    for category in ("TRANSIENT_INFRA", "DATA_QUALITY", "CODE_BUG", "CONFIG", "UNKNOWN"):
        if category not in knowledge.playbooks:
            problems.append(f"playbook missing for {category}")
    for p in problems:
        print("PROBLEM:", p)
    print("knowledge OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


def cmd_graph(cfg, pack, out: str, png: bool):
    """Export the workflow as Mermaid, and optionally as a PNG. Both are made on this machine."""
    mermaid = to_mermaid(build_workflow(cfg, pack, LocalIncidentStore(cfg["state_dir"])))
    path = Path(out)
    path.write_text(mermaid)
    print(mermaid)
    print(f"wrote {path.resolve()}")
    if png:
        png_path = path.with_suffix(".png")
        render_png(path, png_path)
        print(f"wrote {png_path.resolve()}")


def render_png(source: Path, target: Path):
    """Render on this machine with mermaid-cli through npx (needs Node.js; the first run downloads the tool)."""
    npx = shutil.which("npx")
    if npx is None:
        sys.exit(f"PNG not rendered: npx was not found, install Node.js. {source} is up to date.")
    command = [npx, "-y", "@mermaid-js/mermaid-cli", "-i", str(source), "-o", str(target), "-b", "white"]
    code = subprocess.run(command).returncode
    if code != 0:
        sys.exit(f"PNG not rendered: mermaid-cli failed (exit {code}, output above). {source} is up to date.")


def configure_logging(cfg: dict):
    """Compact console output: the investigation trace is the main signal; library chatter is hidden."""
    settings = cfg.get("logging", {})
    logging.basicConfig(level=getattr(logging, settings.get("level", "INFO")),
                        format="%(asctime)s %(levelname)-5s %(message)s", datefmt="%H:%M:%S")  # fmt: skip
    for noisy in ("httpx", "httpcore", "google", "urllib3", "google_adk", "LiteLLM"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # ADK prints a traceback for every failed node, including an invalid LLM answer that we retry. The trace reports
    # both, and a real failure still raises.
    logging.getLogger("google_adk.google.adk.workflow._node_runner").setLevel(logging.CRITICAL)
    # Each LLM call is already traced (role, purpose, duration, validity); hide the raw HTTP request lines.
    logging.captureWarnings(True)
    logging.getLogger("py.warnings").setLevel(logging.ERROR)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="df-agent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("listen")
    sub.add_parser("once")
    replay = sub.add_parser("replay")
    replay.add_argument("--ref", required=True, help="domain reference, e.g. a job_id")
    approve = sub.add_parser("approve")
    approve.add_argument("--incident", required=True)
    approve.add_argument("--yes", action="store_true", help="approve every pending action without prompting")
    approve.add_argument("--action", type=int, help="database id of one pending action (non-interactive)")
    approve.add_argument("--decision", choices=["approve", "reject"], help="decision for --action")
    approve.add_argument("--actor", help="who decided (default: your OS user)")
    approve.add_argument("--comment", default="")
    approve.add_argument("--json", action="store_true", help="print the result as JSON (used by the IIM API)")
    sub.add_parser("knowledge-check")
    graph = sub.add_parser("graph", help="export the agent workflow as a Mermaid diagram")
    graph.add_argument("--out", default="graph.mmd")
    graph.add_argument("--png", action="store_true", help="also render a PNG with mermaid-cli (needs Node.js)")
    ev =sub.add_parser("eval", help="replay recorded incident cases and report accuracy")
    ev.add_argument("--live", action="store_true", help="also run live verification tools (GCP calls)")
    ev_add = sub.add_parser("eval-add", help="save an investigated incident as an eval case")
    ev_add.add_argument("--incident", required=True)
    ev_add.add_argument("--expected", required=True, help="correct category, e.g. CONFIG")
    ev_add.add_argument("--note", default="")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    configure_logging(cfg)
    if args.cmd == "knowledge-check":
        sys.exit(cmd_knowledge_check(cfg))
    if args.cmd == "eval-add":
        from incident_core.evals import add_case

        print(f"saved {add_case(cfg, args.incident, args.expected, args.note)}")
        return
    if args.cmd == "eval":
        from incident_core.evals import print_eval, run_eval

        pack = load_pack(cfg)
        result = run_eval(cfg, pack, live=args.live)
        print_eval(result)
        sys.exit(0 if result["accuracy"] == 1.0 else 1)
    pack = load_pack(cfg)
    if args.cmd == "graph":
        cmd_graph(cfg, pack, args.out, args.png)
        return
    store = make_store(cfg, pack)
    if args.cmd == "approve":
        if (args.action is None) != (args.decision is None):
            parser.error("--action and --decision go together")
        cmd_approve(cfg, pack, store, args.incident, args.yes, args.action, args.decision, args.actor, args.comment,
                    args.json)  # fmt: skip
        return
    live = start_live(cfg)
    try:
        if args.cmd in ("listen", "once"):
            cmd_pull(cfg, pack, store, once=args.cmd == "once", live=live)
        elif args.cmd == "replay":
            cmd_replay(cfg, pack, store, args.ref, live=live)
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        stop_live(live)


if __name__ == "__main__":
    main()
