import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentpipe.harnesses import run_claude, run_opencode
from agentpipe.models import Execution, ExecutionError, Workspace


@pytest.fixture
def context(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    return Execution(
        run_id="run",
        run_dir=str(run_dir),
        repository=str(worktree),
        task="Replace the greeting.",
        base_commit="a" * 40,
        step_name="work",
        visit_id=7,
        attempt=2,
        prompt="Keep the file format.",
        workspace=Workspace(path=str(worktree), branch="agentpipe-run"),
        revision="b" * 40,
        feedback="Use an informal greeting.",
    )


def executable(tmp_path, monkeypatch, name, contents):
    binary = tmp_path / name
    binary.write_text(f"#!{sys.executable}\n" + contents, encoding="utf-8")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])


@pytest.mark.parametrize("final", [True, False])
def test_opencode_uses_final_completed_message(tmp_path, monkeypatch, context, final):
    monkeypatch.setenv("TEST_FINAL", str(final))
    executable(tmp_path, monkeypatch, "opencode", '''
import json, os, sys
args = sys.argv[1:]
assert args[0] == "run" and args[args.index("--format") + 1] == "json"
assert "--standalone" in args
prompt = sys.stdin.read()
assert os.getcwd() in prompt
assert "Replace the greeting." in prompt and "Use an informal greeting." in prompt
assert "b" * 40 in prompt

def event(kind, message, **part):
    print(json.dumps({"type": kind, "part": {"messageID": message, **part}}))

def delivery(commit):
    return json.dumps({"outcome": "delivered", "outputs": {"commit": commit}})

event("step_start", "before-edit")
event("text", "before-edit", text=delivery("b" * 40))
event("step_finish", "before-edit", reason="tool-calls")
event("step_start", "after-edit")
if os.environ["TEST_FINAL"] == "True":
    result = delivery("c" * 40)
    event("text", "after-edit", text=result[:24])
    event("text", "after-edit", text=result[24:])
else:
    event("text", "after-edit", text="Implemented and delivered the task.")
event("step_finish", "after-edit", reason="stop")
''')
    if final:
        result = asyncio.run(run_opencode(context))
        assert result.model_dump() == {"outcome": "delivered", "outputs": {"commit": "c" * 40}}
    else:
        with pytest.raises(ExecutionError, match="final response is not a JSON handoff"):
            asyncio.run(run_opencode(context))
    assert (tmp_path / "run/logs/7/2/opencode.stdout.jsonl").is_file()


def test_opencode_retains_failed_process_diagnostics(tmp_path, monkeypatch, context):
    executable(tmp_path, monkeypatch, "opencode", '''
import sys
print("partial output")
print("provider refused permission", file=sys.stderr)
sys.exit(29)
''')
    with pytest.raises(ExecutionError, match="exited with status 29"):
        asyncio.run(run_opencode(context))
    logs = tmp_path / "run/logs/7/2"
    assert (logs / "opencode.stdout.jsonl").read_text() == "partial output\n"
    assert "provider refused permission" in (logs / "opencode.stderr.log").read_text()


@pytest.fixture
def review_context(context):
    def git(*args):
        return subprocess.check_output(("git", "-C", context.repository, *args), text=True).strip()

    git("init", "-b", "agentpipe-run")
    git("config", "user.name", "AgentPipe tests")
    git("config", "user.email", "agentpipe@example.test")
    git("config", "commit.gpgSign", "false")
    git("config", "core.hooksPath", os.devnull)
    git("config", "diff.custom.command", "false")
    git("config", "diff.custom.textconv", "false")

    directory = Path(context.repository)
    (directory / ".gitattributes").write_text("hello.txt diff=custom\n")
    workfile = directory / "hello.txt"
    workfile.write_text("Good morning!\n")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    workfile.write_text("Hi!\n")
    git("commit", "-am", "delivery")
    delivery = git("rev-parse", "HEAD")
    workfile.write_text("Not in either revision.\n")
    return context.model_copy(update={"base_commit": base, "revision": delivery, "step_name": "review"})


@pytest.mark.parametrize(
    ("case", "error"),
    [("valid", None), ("mcp", "unexpected reviewer tools"), ("stale", "delivered commit")],
)
def test_claude_reviews_exact_patch_and_requires_safe_structured_result(
    tmp_path, monkeypatch, review_context, case, error,
):
    monkeypatch.setenv("TEST_CASE", case)
    monkeypatch.setenv("TEST_REVISION", review_context.revision)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "absent"))
    executable(tmp_path, monkeypatch, "claude", '''
import json, os, sys
args = sys.argv[1:]
assert "-p" in args and args[args.index("--tools") + 1] == ""
assert "--strict-mcp-config" in args and "--bare" in args
revision = os.environ["TEST_REVISION"]
prompt = sys.stdin.read()
assert revision in prompt
assert "-Good morning!" in prompt and "+Hi!" in prompt
assert "Not in either revision." not in prompt
case = os.environ["TEST_CASE"]
print(json.dumps({
    "type": "system", "subtype": "init", "tools": [], "plugins": [],
    "mcp_servers": [{"name": "external", "status": "connected"}] if case == "mcp" else [],
}))
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "result": "approved",
    "structured_output": {
        "outcome": "changes_requested",
        "outputs": {"commit": "0" * 40 if case == "stale" else revision, "feedback": "Use Hello."},
    },
}))
''')
    if error is not None:
        with pytest.raises(ExecutionError, match=error):
            asyncio.run(run_claude(review_context))
    else:
        result = asyncio.run(run_claude(review_context))
        assert result.model_dump() == {
            "outcome": "changes_requested", "outputs": {"commit": review_context.revision, "feedback": "Use Hello."},
        }
