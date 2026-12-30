"""Code-change proposals (df-agent.md §25): the agent recommends the actual edit to the pipeline code.

The model never writes a diff. It returns small {path, find, replace} edits against files Sherlock chose and showed it;
Sherlock validates them against the real files and builds the git-style diff itself. Nothing is written to the repo.
"""

import ast
import asyncio
import difflib
import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from incident_core.agents.common import evidence_text
from incident_core.guard import clean_root_cause, clean_text
from incident_core.llm import structured
from incident_core.trace import tracer

_SKIP = {".git", ".venv", ".venv-agent", "venv", "node_modules", "__pycache__", ".terraform", "actions", ".state",
         ".pytest_cache", "dist", "build", "docs"}  # fmt: skip
_SENSITIVE = ("tfstate", ".env", "credential", "secret", "key.json")
SOURCE_SUFFIXES = {".py", ".yaml", ".yml", ".sql", ".json", ".toml", ".cfg", ".ini"}
OUT_OF_SCOPE = (".tf", ".tfvars")  # infrastructure changes are config proposals, never code patches
MAX_FILES = 4
MAX_FILE_CHARS = 16000

_FRAME = re.compile(r'File "([^"]+)", line \d+')
_TICKED = re.compile(r"`([^`\n]{3,}?)`")
_PATHLIKE = re.compile(r"[\w.-]+(?:/[\w.-]+)+\.\w+")


# --- read-only repo access ------------------------------------------------------------------------------
def safe_path(root: Path, rel: str) -> Path:
    """Read-only access confined to the repo, excluding venvs, state and anything secret-looking."""
    root = root.resolve()
    path = (root / rel).resolve()
    if path != root and root not in path.parents:
        raise ValueError("path outside repository")
    if any(part in _SKIP for part in path.relative_to(root).parts) or any(s in path.name for s in _SENSITIVE):
        raise ValueError("path not allowed")
    return path


def repo_files(root: Path, limit: int = 4000) -> list:
    """Source files of the repo (relative paths), skipping venvs, build output, state and secrets."""
    out = []
    root = root.resolve()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in _SKIP or part.startswith(".") for part in rel.parts[:-1]):
            continue
        if not path.is_file() or path.suffix not in SOURCE_SUFFIXES or any(s in path.name for s in _SENSITIVE):
            continue
        if path.stat().st_size > 200_000:
            continue
        out.append(rel.as_posix())
        if len(out) >= limit:
            break
    return out


def _is_test(rel: str) -> bool:
    return "/tests/" in f"/{rel}" or Path(rel).name.startswith("test_")


def _symbols(text: str) -> set:
    """Code-looking names quoted in the runbook/action text: CamelCase, snake_case or dotted (not plain words)."""
    out = set()
    for token in _TICKED.findall(text):
        match = re.match(r"[A-Za-z_][\w.]*", token.strip())  # `ReadFromText(..., coder=...)` → ReadFromText
        if not match or "/" in token.split("(")[0]:
            continue
        name = match.group(0).strip(".")
        if name.isupper():
            continue
        if "_" in name or "." in name or re.search(r"[a-z][A-Z]", name):
            out.add(name.split(".")[-1] if name.count(".") == 1 and name.split(".")[0].islower() else name)
    return {s for s in out if len(s) >= 4}


def candidate_files(root: Path, texts: list, limit: int = MAX_FILES, ignore: set = frozenset()) -> list:
    """[(rel_path, reason)] most likely to need the change: traceback frames, named paths, named symbols.
    `ignore`: names that are not pipeline code (e.g. the agent's own tool names quoted in runbooks)."""
    files = [f for f in repo_files(root) if not _is_test(f)]
    scores: dict = {}

    def add(rel, points, reason):
        score, reasons = scores.get(rel, (0, []))
        if reason not in reasons:
            reasons.append(reason)
        scores[rel] = (score + points, reasons)

    joined = "\n".join(texts)
    for frame in set(_FRAME.findall(joined)):
        if "site-packages" in frame or frame.startswith("<"):
            continue
        parts = Path(frame).parts
        for rel in files:
            rp = Path(rel).parts
            if len(rp) >= 2 and len(parts) >= 2 and parts[-2:] == rp[-2:]:
                add(rel, 10, f"in the traceback ({frame})")
    for token in set(_PATHLIKE.findall(joined)):
        for rel in files:
            if rel == token or rel.endswith("/" + token):
                add(rel, 8, f"named in the runbook/plan ({token})")
    symbols = _symbols(joined) - set(ignore)
    if symbols:
        uses = {s: re.compile(rf"\b{re.escape(s)}\b") for s in symbols}
        defines = {s: re.compile(rf"^\s*(class|def)\s+{re.escape(s)}\b", re.M) for s in symbols}
        for rel in files:
            try:
                content = (root / rel).read_text(errors="replace")
            except OSError:
                continue
            code = rel.endswith(".py")
            for symbol, pattern in uses.items():
                if defines[symbol].search(content):
                    add(rel, 7, f"defines `{symbol}`")
                elif pattern.search(content):
                    # Class-style names (ReadFromText) are code; snake_case may be config or prose.
                    add(rel, (3 if re.search(r"[a-z][A-Z]|^[A-Z]", symbol) else 1) if code else 1, f"uses `{symbol}`")
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1][0], kv[0]))
    return [(rel, "; ".join(reasons)) for rel, (_, reasons) in ranked[:limit]]


# --- model output -----------------------------------------------------------------------------------------
class FileEdit(BaseModel):
    path: str = Field(description="File path relative to the repository root, exactly as shown in the FILES section.")
    find: str = Field(description="Exact existing lines to replace, copied verbatim from the file (whole lines with "
                                  "indentation) and unique in that file. Empty only when creating a new file.")
    replace: str = Field(description="The complete new lines that replace `find` (real code, no placeholders).")


class CodeChangeOut(BaseModel):
    explanation: str = Field(description="What the change does and why it fixes the root cause (2-5 sentences).")
    edits: list[FileEdit] = Field(description="Smallest set of edits that fixes the root cause (1-6 edits).")


# --- validation + diff ------------------------------------------------------------------------------------
def _locate(content: str, find: str):
    """(start, end) of the unique match of `find`, tolerating trailing whitespace; or an error string."""
    count = content.count(find)
    if count == 1:
        start = content.index(find)
        return start, start + len(find)
    if count > 1:
        return f"matches {count} places; include more surrounding lines so it is unique"
    # Retry line by line, ignoring trailing whitespace (models often drop it).
    want = [line.rstrip() for line in find.strip("\n").splitlines()]
    lines = content.splitlines(keepends=True)
    hits = [i for i in range(len(lines) - len(want) + 1)
            if [line.rstrip() for line in lines[i:i + len(want)]] == want]  # fmt: skip
    if len(hits) == 1:
        start = sum(len(line) for line in lines[:hits[0]])
        return start, start + sum(len(line) for line in lines[hits[0]:hits[0] + len(want)])
    return "not found in the file (copy the lines exactly)" if not hits else f"matches {len(hits)} places"


def _diff_lines(lines: list) -> list:
    out = []
    for line in lines:
        if line.endswith("\n"):
            out.append(line)
        else:  # last line without a newline: git's marker keeps the patch valid
            out.append(line + "\n")
            out.append("\\ No newline at end of file\n")
    return out


def unified_diff(rel: str, old: str | None, new: str) -> str:
    header = [f"diff --git a/{rel} b/{rel}\n"]
    if old is None:
        header.append("new file mode 100644\n")
    body = difflib.unified_diff((old or "").splitlines(keepends=True), new.splitlines(keepends=True),
                                fromfile="/dev/null" if old is None else f"a/{rel}", tofile=f"b/{rel}")  # fmt: skip
    return "".join(header + _diff_lines(list(body)))


def apply_edits(root: Path, edits: list) -> tuple:
    """Applies edits in memory. Returns (diff, changed_files, problems); diff is "" if any edit was rejected."""
    originals: dict = {}  # rel -> original content (None = new file)
    current: dict = {}
    problems = []
    for n, edit in enumerate(edits, 1):
        rel = edit.path.strip().removeprefix("./").lstrip("/")
        label = f"edit {n} ({rel})"
        if rel.endswith(OUT_OF_SCOPE):
            problems.append(f"{label}: infrastructure files are out of scope for a code change")
            continue
        try:
            path = safe_path(root, rel)
        except ValueError as exc:
            problems.append(f"{label}: {exc}")
            continue
        if rel not in current:
            originals[rel] = path.read_text() if path.is_file() else None
            current[rel] = originals[rel]
        content = current[rel]
        if not edit.find.strip():
            if content is not None:
                problems.append(f"{label}: `find` is empty but the file exists; copy the lines to replace")
                continue
            current[rel] = edit.replace if edit.replace.endswith("\n") else edit.replace + "\n"
            continue
        if content is None:
            problems.append(f"{label}: file does not exist")
            continue
        where = _locate(content, edit.find)
        if isinstance(where, str):
            problems.append(f"{label}: `find` {where}")
            continue
        start, end = where
        replacement = edit.replace
        if content[start:end].endswith("\n") and not replacement.endswith("\n"):
            replacement += "\n"
        current[rel] = content[:start] + replacement + content[end:]
    for rel, new in current.items():
        if rel.endswith(".py") and new is not None:
            try:
                ast.parse(new)
            except SyntaxError as exc:
                problems.append(f"{rel}: the change would not compile ({exc.msg}, line {exc.lineno})")
    changed = [rel for rel in current if current[rel] != originals[rel]]
    if problems or not changed:
        return "", changed, problems or ["the edits change nothing"]
    return "".join(unified_diff(rel, originals[rel], current[rel]) for rel in changed), changed, []


# --- the proposal -----------------------------------------------------------------------------------------
SYSTEM = (
    "You are a senior engineer fixing a production incident in this repository. Propose the smallest correct code "
    "change that fixes the ROOT CAUSE in the code (not a workaround for one file). Return edits: every `find` must be "
    "copied exactly from the FILES shown (whole lines, same indentation) and be unique in its file. Keep the existing "
    "style. You may add a unit test as a new file (empty `find`). Never delete files or data, never change "
    "infrastructure (Terraform), credentials or unrelated code, and never use placeholders like '...'."
)


async def propose_code_change(ctx, llm, root: Path, state: dict, action: dict, runbook_text: str, attempts: int = 2,
                              ignore: set = frozenset()):
    """Returns {patch, explanation, files, considered} or {problems, considered} when no valid change came back."""
    rc = state["root_cause"]
    evidence = state.get("evidence", [])
    texts = [runbook_text, action.get("description") or "", "\n".join(action.get("steps") or []),
             rc.get("summary") or "", rc.get("digest_text") or "",
             json.dumps([e.get("data") for e in evidence], default=str)]  # fmt: skip
    considered = await asyncio.to_thread(candidate_files, root, texts, ignore=ignore)
    if not considered:
        tracer().event("action_planner", "note", "code change: no candidate files found in the pipeline repo")
        return {"problems": ["no candidate files found in the repository"], "considered": []}
    tracer().event("action_planner", "tool", f"code change: reading {[f for f, _ in considered]}",
                   files=[{"path": f, "why": why} for f, why in considered])  # fmt: skip

    blocks, checked = [], set()  # source code is checked for literal secrets here; the gate then trusts these exact lines
    safe = clean_root_cause(rc)
    for rel, why in considered:
        content = (root / rel).read_text(errors="replace")
        if len(content) > MAX_FILE_CHARS:
            content = content[:MAX_FILE_CHARS] + "\n# … (truncated)\n"
        content = clean_text(content, code=True)
        checked.update(content.split("\n"))
        blocks.append(f"### {rel}   (why: {why})\n```\n{content}\n```")
    user = (f"ROOT CAUSE: {rc.get('category')}: {safe.get('summary')}\n\n"
            f"ERROR DIGEST:\n{safe.get('digest_text') or 'none'}\n\n"
            f"PROPOSED ACTION: {action.get('description')}\n\n"
            f"RUNBOOK:\n{runbook_text[:4000]}\n\n"
            f"EVIDENCE (summaries):\n{evidence_text(evidence, 3000, include_data=False)}\n\n"
            f"FILES:\n\n" + "\n\n".join(blocks))  # fmt: skip

    feedback = ""
    problems = []
    for _ in range(attempts):
        out = await structured(ctx, llm, CodeChangeOut, SYSTEM, user + feedback, role="code_writer", purpose="code_change",
                               code=True, trusted=checked)  # fmt: skip
        if out is None or not out.edits:
            problems = problems or ["the model returned no edits"]
            break
        diff, files, problems = apply_edits(root, out.edits)
        if diff:
            added = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
            removed = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---"))
            tracer().event("action_planner", "decision", f"code change proposed: {files} (+{added} −{removed})")
            return {"patch": diff, "explanation": out.explanation, "files": files,
                    "considered": [f for f, _ in considered]}  # fmt: skip
        tracer().event("action_planner", "note", f"code change rejected: {'; '.join(problems)[:300]}")
        feedback = ("\n\nYOUR PREVIOUS EDITS WERE REJECTED:\n- " + "\n- ".join(problems)
                    + "\nReturn corrected edits; copy `find` text exactly from FILES.")  # fmt: skip
    return {"problems": problems, "considered": [f for f, _ in considered]}
