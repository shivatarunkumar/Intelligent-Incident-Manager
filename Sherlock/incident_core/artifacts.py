"""Where incident files go (ACTIONS_PATH in Sherlock/.env, project.md §5).

- Local folder (default `actions`): files are written straight to <ACTIONS_PATH>/<incident_id>/; nothing else to do.
- gs://bucket/prefix: files are written to a local staging folder during the run, then `publish` uploads them to
  gs://bucket/prefix/<incident_id>/ and deletes the local copy, so a pod never fills up. Files of an earlier run of
  the same incident move to <incident_id>/history/<timestamp>/ first. The agent's identity needs
  roles/storage.objectUser on that bucket (the user provides the bucket).
"""

import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


def is_gcs(cfg: dict) -> bool:
    return str(cfg.get("actions_uri", "")).startswith("gs://")


def uri_for(cfg: dict, incident_id: str) -> str:
    """Where this incident's files live for readers (the UI): a local folder or gs://… prefix."""
    base = str(cfg.get("actions_uri") or cfg["actions_dir"]).rstrip("/")
    return f"{base}/{incident_id}"


def _split(uri: str):
    bucket, _, prefix = uri[len("gs://"):].partition("/")
    return bucket, prefix.strip("/")


def publish(cfg: dict, incident_id: str, credentials=None) -> str:
    """Uploads the incident folder when ACTIONS_PATH is gs://; returns the incident's artifacts URI."""
    uri = uri_for(cfg, incident_id)
    if not is_gcs(cfg):
        return uri
    local = Path(cfg["actions_dir"]) / incident_id
    if not local.exists():
        return uri

    from google.cloud import storage

    bucket_name, base = _split(uri)
    client = storage.Client(project=(cfg.get("gcp") or {}).get("project"), credentials=credentials)
    bucket = client.bucket(bucket_name)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    for blob in client.list_blobs(bucket_name, prefix=f"{base}/"):
        rel = blob.name[len(base) + 1:]
        if rel.startswith("history/") or rel.startswith("details/history/"):
            continue
        bucket.copy_blob(blob, bucket, f"{base}/history/{stamp}/{rel}")
        blob.delete()
    files = [p for p in local.rglob("*") if p.is_file()]
    for path in files:
        bucket.blob(f"{base}/{path.relative_to(local).as_posix()}").upload_from_filename(str(path))
    shutil.rmtree(local)
    log.info("uploaded %d file(s) to %s", len(files), uri)
    return uri
