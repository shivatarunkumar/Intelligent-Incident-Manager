"""Code-change proposals (df-agent.md §25): file selection, edit validation, git-style diff, model retry."""

import shutil
import subprocess

import pytest

from incident_core.agents.coder import (CodeChangeOut, FileEdit, apply_edits, candidate_files,
                                        propose_code_change)
from incident_core.agents.reviewers import git_apply_check

PIPELINE = '''import apache_beam as beam


def build(p, input_file):
    lines = p | "ReadLines" >> beam.io.ReadFromText(input_file, skip_header_lines=1)
    return lines | "Parse" >> beam.ParDo(ParseRecord())
'''
PARSE = '''class ParseRecord:
    def process(self, line):
        yield line.split(",")
'''
RUNBOOK = "read the file with that encoding: `ReadFromText(..., coder=...)`, or decode in `ParseRecord`; `encoding`"


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "dataflow-job/pipeline/transforms").mkdir(parents=True)
    (tmp_path / "dataflow-job/pipeline/pipeline.py").write_text(PIPELINE)
    (tmp_path / "dataflow-job/pipeline/transforms/parse.py").write_text(PARSE)
    (tmp_path / "dataflow-job/tests").mkdir()
    (tmp_path / "dataflow-job/tests/test_parse.py").write_text("from x import ParseRecord, ReadFromText\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/diagram.json").write_text('{"n": "ReadFromText ParseRecord"}')
    (tmp_path / "infra").mkdir()
    (tmp_path / "infra/main.tf").write_text("# terraform\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    return tmp_path


def test_candidates_come_from_traceback_and_runbook_symbols(repo):
    frame = 'File "/template/pipeline/transforms/parse.py", line 3, in process'
    files = [f for f, _ in candidate_files(repo, [RUNBOOK, frame])]
    assert files[0] == "dataflow-job/pipeline/transforms/parse.py"  # traceback frame ranks first
    assert "dataflow-job/pipeline/pipeline.py" in files
    assert not any(f.startswith(("docs/", "dataflow-job/tests/")) for f in files)  # no docs or tests


def test_valid_edit_builds_a_git_diff_that_applies(repo):
    edit = FileEdit(path="dataflow-job/pipeline/pipeline.py",
                    find='    lines = p | "ReadLines" >> beam.io.ReadFromText(input_file, skip_header_lines=1)\n',
                    replace='    lines = p | "ReadLines" >> beam.io.ReadFromText(\n'
                            '        input_file, skip_header_lines=1, coder=Latin1Coder())\n')
    test = FileEdit(path="dataflow-job/tests/test_encoding.py", find="", replace="def test_latin1():\n    assert True")
    diff, files, problems = apply_edits(repo, [edit, test])
    assert problems == [] and files == ["dataflow-job/pipeline/pipeline.py", "dataflow-job/tests/test_encoding.py"]
    assert "diff --git a/dataflow-job/pipeline/pipeline.py b/dataflow-job/pipeline/pipeline.py" in diff
    assert "+        input_file, skip_header_lines=1, coder=Latin1Coder())" in diff
    assert "new file mode 100644" in diff and "--- /dev/null" in diff
    assert (repo / "dataflow-job/pipeline/pipeline.py").read_text() == PIPELINE  # the repo is never modified
    if shutil.which("git"):
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        assert git_apply_check(str(repo), diff)["applies"]


def test_trailing_whitespace_in_find_is_tolerated(repo):
    edit = FileEdit(path="dataflow-job/pipeline/transforms/parse.py",
                    find="    def process(self, line):   \n        yield line.split(\",\")",
                    replace="    def process(self, line):\n        yield line.rstrip(\"\\n\").split(\",\")")
    diff, _, problems = apply_edits(repo, [edit])
    assert problems == [] and '+        yield line.rstrip("\\n").split(",")' in diff


@pytest.mark.parametrize("edit, reason", [
    (FileEdit(path="dataflow-job/pipeline/pipeline.py", find="nope", replace="x"), "not found"),
    (FileEdit(path="dataflow-job/pipeline/pipeline.py", find="input_file", replace="x"), "matches"),
    (FileEdit(path="dataflow-job/pipeline/transforms/parse.py", find="        yield line.split(\",\")",
              replace="        yield (line.split(\",\")"), "would not compile"),
    (FileEdit(path="../outside.py", find="", replace="x = 1"), "outside repository"),
    (FileEdit(path=".env", find="SECRET=1", replace="SECRET=2"), "not allowed"),
    (FileEdit(path="infra/main.tf", find="# terraform", replace="# x"), "out of scope"),
    (FileEdit(path="dataflow-job/pipeline/pipeline.py", find="", replace="x = 1"), "file exists"),
])
def test_invalid_edits_are_rejected(repo, edit, reason):
    diff, _, problems = apply_edits(repo, [edit])
    assert diff == "" and reason in " ".join(problems)


class FakeLLM:
    """Returns the queued structured outputs in order (like a model correcting itself after feedback)."""

    model = "fake-coder"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts = []

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        self.prompts.append(messages[-1].content)
        return self.outputs.pop(0)


def test_proposal_retries_with_feedback_until_the_edit_is_valid(repo):
    bad = CodeChangeOut(explanation="x", edits=[FileEdit(path="dataflow-job/pipeline/pipeline.py",
                                                         find="does not exist", replace="y")])
    good = CodeChangeOut(explanation="Decode lines as Latin-1 when they are not UTF-8.", edits=[
        FileEdit(path="dataflow-job/pipeline/transforms/parse.py", find="        yield line.split(\",\")",
                 replace="        yield line.strip().split(\",\")")])
    llm = FakeLLM([bad, good])
    state = {"root_cause": {"category": "CODE_BUG", "summary": "UnicodeDecodeError"}, "evidence": []}
    result = propose_code_change(llm, repo, state, {"description": "fix encoding"}, RUNBOOK)
    assert result["files"] == ["dataflow-job/pipeline/transforms/parse.py"]
    assert "+        yield line.strip().split(\",\")" in result["patch"]
    assert "YOUR PREVIOUS EDITS WERE REJECTED" in llm.prompts[1] and "not found" in llm.prompts[1]
