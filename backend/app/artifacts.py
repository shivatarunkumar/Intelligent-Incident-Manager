"""Read an incident's files from where the agent put them (incidents.artifacts_uri: local folder or gs://…).

Only the files below can be read, so a request can never reach anything else on disk or in the bucket.
"""

import asyncio
from pathlib import Path

# name in the URL → path inside the incident folder
FILES = {
    "report.pdf": "report.pdf",
    "change.md": "change.md",
    "report.md": "details/report.md",
    "evidence.json": "details/evidence.json",
    "trace.md": "details/trace.md",
    "review.md": "details/review.md",
    "change_request.json": "details/change_request.json",
    "proposed.patch": "details/proposed.patch",
}
MEDIA_TYPES = {".pdf": "application/pdf", ".md": "text/markdown; charset=utf-8", ".json": "application/json",
               ".patch": "text/x-diff; charset=utf-8"}


def media_type(name: str) -> str:
    return MEDIA_TYPES.get(Path(name).suffix, "application/octet-stream")


def read_local(folder: str, name: str) -> bytes | None:
    rel = FILES[name]
    for candidate in (Path(folder) / rel, Path(folder) / Path(rel).name):  # second: older flat layout
        if candidate.is_file():
            return candidate.read_bytes()
    return None


def _read_gcs(uri: str, name: str) -> bytes | None:
    from google.cloud import storage
    from google.cloud.exceptions import NotFound

    bucket, _, prefix = uri[len("gs://"):].partition("/")
    blob = storage.Client().bucket(bucket).blob(f"{prefix.strip('/')}/{FILES[name]}")
    try:
        return blob.download_as_bytes()
    except NotFound:
        return None


async def read(artifacts_uri: str, name: str) -> bytes | None:
    if name not in FILES or not artifacts_uri:
        return None
    if artifacts_uri.startswith("gs://"):
        return await asyncio.to_thread(_read_gcs, artifacts_uri, name)
    return await asyncio.to_thread(read_local, artifacts_uri, name)
