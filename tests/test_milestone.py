import asyncio
import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from agentpipe.models import Execution, Result
from agentpipe.runner import ACTIONS, HARNESSES, Runner
from agentpipe.store import Store


EXAMPLE = Path(__file__).resolve().parents[1] / "examples"


def git(repository, *args):
    return subprocess.run(
        ["git", "-C", str(repository), *args], check=True, text=True, capture_output=True,
    ).stdout.strip()


def crash(call):
    process = multiprocessing.get_context("fork").Process(target=call)
    process.start()
    process.join(10)
    if process.is_alive():
        process.kill()
        process.join()
        pytest.fail("runner did not reach the crash boundary")
    assert process.exitcode == 77


class Rig:
    def __init__(self, path):
        self.path = path
        self.repo = path / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "AgentPipe tests")
        git(self.repo, "config", "user.email", "agentpipe@example.test")
        (self.repo / "base.txt").write_text("base\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.example = shutil.copytree(EXAMPLE, path / "example")
        self.pipeline = self.example / "implement-and-review.yaml"
        self.events = self.path / "events.jsonl"
        self.actions = dict(ACTIONS)
        self.harnesses = {
            "opencode": replace(HARNESSES["opencode"], run=self.worker),
            "claude-code": replace(HARNESSES["claude-code"], run=self.reviewer),
        }
        self.reject_all = False
        self.invalid = None

    def runner(self):
        return Runner(self.path / "state", actions=self.actions, harnesses=self.harnesses)

    def start(self):
        return asyncio.run(self.runner().start(self.pipeline, "Create greeting.txt", self.repo, "main"))

    def resume(self, run_id):
        return asyncio.run(self.runner().resume(run_id))

    def log(self, context: Execution):
        with self.events.open("a") as stream:
            stream.write(context.model_dump_json() + "\n")

    def calls(self):
        return [Execution.model_validate_json(line) for line in self.events.read_text().splitlines()] if self.events.exists() else []

    def rows(self, run_id, query):
        with sqlite3.connect(self.path / "state" / run_id / "run.sqlite3") as connection:
            return connection.execute(query).fetchall()

    async def worker(self, context):
        self.log(context)
        if self.invalid == "no revision":
            return Result(outcome="delivered", outputs={})
        if self.invalid == "unknown outcome":
            return Result(outcome="not_a_delivery", outputs={})
        workspace = Path(context.workspace.path)
        greeting = workspace / "greeting.txt"
        with greeting.open("a") as stream:
            stream.write((context.feedback or "hello") + "\n")
        git(workspace, "add", "greeting.txt")
        git(workspace, "commit", "-m", "greeting delivery")
        return Result(outcome="delivered", outputs={"commit": git(workspace, "rev-parse", "HEAD")})

    async def reviewer(self, context):
        self.log(context)
        if self.invalid == "no feedback":
            return Result(outcome="changes_requested", outputs={"commit": context.revision})
        if self.invalid == "stale commit":
            return Result(outcome="approved", outputs={"commit": self.base})
        if self.invalid == "modified workspace":
            (Path(context.workspace.path) / "greeting.txt").write_text("modified\n")
            return Result(outcome="approved", outputs={"commit": context.revision})
        if self.reject_all or git(context.workspace.path, "show", f"{context.revision}:greeting.txt") == "hello":
            return Result(outcome="changes_requested", outputs={"commit": context.revision, "feedback": "reviewed"})
        return Result(outcome="approved", outputs={"commit": context.revision})


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_rework_pins_approval_and_never_touches_user_checkout(rig):
    (rig.repo / "base.txt").write_text("uncommitted user change\n")
    (rig.repo / "user.txt").write_text("user file\n")
    checkout_status = git(rig.repo, "status", "--porcelain=v1")
    run_id = rig.start()
    status = rig.resume(run_id)
    work, review, rework, approval = rig.calls()
    assert [call.step_name for call in (work, review, rework, approval)] == ["work", "review", "work", "review"]
    assert {call.workspace.path for call in rig.calls()} == {status["workspace"]["path"]}
    assert len(git(rig.repo, "worktree", "list").splitlines()) == 2
    assert work.base_commit == review.base_commit == rig.base
    assert rework.feedback == "reviewed" and rework.revision == review.revision
    assert status["state"] == "finished"
    assert status["approved_commit"] == approval.revision != review.revision
    assert git(work.workspace.path, "show", f"{status['approved_commit']}:greeting.txt") == "hello\nreviewed"
    assert git(rig.repo, "rev-parse", "HEAD") == rig.base
    assert git(rig.repo, "status", "--porcelain=v1") == checkout_status
    assert (rig.repo / "base.txt").read_text() == "uncommitted user change\n"
    assert (rig.repo / "user.txt").read_text() == "user file\n"
    # The reported artifact remains pinned after the worktree branch advances.
    git(work.workspace.path, "commit", "--allow-empty", "-m", "later commit")
    assert rig.runner().status(run_id)["approved_commit"] == approval.revision


def test_third_rejection_pauses_with_the_feedback_and_no_fourth_visit(rig):
    rig.reject_all = True
    run_id = rig.start()
    status = rig.resume(run_id)
    assert status["state"] == "paused"
    assert status["last_outcome"] == "changes_requested"
    assert status["feedback"] == "reviewed"
    assert status["revision"] == status["feedback_commit"] == rig.calls()[-1].revision
    assert "max_visits: 3" in status["reason"]
    assert rig.rows(run_id, "SELECT step FROM visits ORDER BY id") == [
        ("prepare",), ("work",), ("review",), ("work",), ("review",), ("work",), ("review",),
    ]
    assert rig.resume(run_id) == status


@pytest.mark.parametrize(("invalid", "visits", "reason"), [
    ("no revision", ["prepare", "work"], "commit"),
    ("unknown outcome", ["prepare", "work"], "unexpected or unrouted outcome"),
    ("no feedback", ["prepare", "work", "review"], "feedback"),
    ("stale commit", ["prepare", "work", "review"], "current delivery"),
    ("modified workspace", ["prepare", "work", "review"], "worktree"),
])
def test_invalid_results_never_schedule_a_successor(rig, invalid, visits, reason):
    rig.invalid = invalid
    run_id = rig.start()
    status = rig.resume(run_id)
    assert status["state"] == "paused"
    assert status["approved_commit"] is None
    assert "execution error" in status["reason"] and reason in status["reason"]
    assert rig.rows(run_id, "SELECT step FROM visits ORDER BY id") == [(step,) for step in visits]
    assert rig.rows(run_id, "SELECT state FROM attempts ORDER BY visit_id")[-1] == ("failed",)


def crash_after_accept(rig, run_id, outcome):
    def child():
        original = Store.accept

        def stop_after_commit(store, visit, attempt, result, *args, **kwargs):
            original(store, visit, attempt, result, *args, **kwargs)
            if result.outcome == outcome:
                os._exit(77)

        Store.accept = stop_after_commit
        rig.resume(run_id)

    crash(child)


def test_resume_after_approval_runs_downstream_once_without_replaying_agents(rig):
    definition = yaml.safe_load(rig.pipeline.read_text())
    definition["steps"]["review"]["routes"]["approved"] = "verify"
    definition["steps"]["verify"] = {
        "action": "git.verify_delivery", "workspace": "prepare.workspace", "routes": {"verified": "finish"},
    }
    rig.pipeline.write_text(yaml.safe_dump(definition))
    verify = rig.actions["git.verify_delivery"].run

    async def record_verify(context):
        rig.log(context)
        return await verify(context)

    rig.actions["git.verify_delivery"] = replace(rig.actions["git.verify_delivery"], run=record_verify)
    run_id = rig.start()
    crash_after_accept(rig, run_id, "approved")
    waiting = rig.runner().status(run_id)
    assert (waiting["step"], waiting["visit_state"], waiting["last_outcome"]) == ("verify", "ready", "approved")
    accepted = waiting["approved_commit"]
    assert accepted == rig.calls()[-1].revision
    (rig.example / "prompts" / "reviewer.md").unlink()
    rig.pipeline.unlink()
    done = rig.resume(run_id)
    assert done["state"] == "finished" and done["approved_commit"] == accepted
    assert rig.resume(run_id) == done
    assert [call.step_name for call in rig.calls()] == ["work", "review", "work", "review", "verify"]
    assert rig.calls()[-1].revision == accepted


def test_resumed_agent_uses_original_prompt_and_routing(rig):
    prompt = rig.example / "prompts" / "worker.md"
    original = prompt.read_text()
    run_id = rig.start()
    crash_after_accept(rig, run_id, "changes_requested")
    prompt.write_text("replaced after interruption")
    rig.pipeline.write_text("invalid definition after interruption")
    assert rig.resume(run_id)["state"] == "finished"
    assert [call.prompt for call in rig.calls() if call.step_name == "work"] == [original, original]


@pytest.mark.parametrize("replace_workspace", [False, True])
def test_interrupted_setup_recovers_only_a_proven_worktree(rig, replace_workspace):
    original = rig.actions["git.create_worktree"].run
    record = rig.path / "created.json"

    async def stop_after_git(context):
        created = await original(context)
        record.write_text(json.dumps(created.outputs["workspace"]))
        os._exit(77)

    rig.actions["git.create_worktree"] = replace(rig.actions["git.create_worktree"], run=stop_after_git)
    run_id = rig.start()
    crash(lambda: rig.resume(run_id))
    waiting = rig.runner().status(run_id)
    assert (waiting["step"], waiting["visit_state"], waiting["attempt"]) == ("prepare", "running", 1)
    workspace = json.loads(record.read_text())
    if replace_workspace:
        git(rig.repo, "worktree", "remove", workspace["path"])
        git(rig.repo, "clone", "--local", str(rig.repo), workspace["path"])
    porcelain = git(rig.repo, "worktree", "list", "--porcelain")
    status = rig.resume(run_id)
    if replace_workspace:
        assert git(rig.repo, "worktree", "list", "--porcelain") == porcelain
        assert status["state"] == "paused" and "interrupted attempt" in status["reason"]
        assert status["workspace"] is None and not rig.calls()
        assert git(workspace["path"], "rev-parse", "HEAD") == rig.base
    else:
        assert len(git(rig.repo, "worktree", "list").splitlines()) == 2
        assert status["state"] == "finished" and status["workspace"] == workspace
        assert rig.rows(run_id, "SELECT state FROM attempts WHERE visit_id = 1") == [("recovered",)]


def test_interrupted_worker_is_not_replayed(rig):
    async def stop_after_commit(context):
        await rig.worker(context)
        os._exit(77)

    rig.harnesses["opencode"] = replace(rig.harnesses["opencode"], run=stop_after_commit)
    run_id = rig.start()
    crash(lambda: rig.resume(run_id))
    paused = rig.resume(run_id)
    assert paused["state"] == "paused" and "process effects are uncertain" in paused["reason"]
    assert paused["last_outcome"] == "created"
    assert rig.rows(run_id, "SELECT step FROM visits ORDER BY id") == [("prepare",), ("work",)]
    assert [context.step_name for context in rig.calls()] == ["work"]


@pytest.mark.parametrize(("change", "error"), [
    (lambda doc: doc.update(start="missing"), "start must name"),
    (lambda doc: doc["steps"]["prepare"].update(action="something.else"), "unknown action"),
    (lambda doc: doc["steps"]["work"].update(harness="something-else"), "unknown harness"),
    (lambda doc: doc["steps"]["prepare"]["routes"].update(created="missing"), "unknown route target"),
    (lambda doc: doc["steps"]["work"].update(workspace="missing.workspace"), "does not name a workspace"),
    (lambda doc: doc.update(start="work"), "before prepare.workspace exists"),
])
def test_invalid_pipeline_has_no_git_side_effects(rig, change, error):
    definition = yaml.safe_load(rig.pipeline.read_text())
    change(definition)
    rig.pipeline.write_text(yaml.safe_dump(definition))
    with pytest.raises(ValueError, match=error):
        rig.start()
    assert len(git(rig.repo, "worktree", "list").splitlines()) == 1
    assert not (rig.path / "state").exists()


def test_state_directory_cannot_modify_the_original_checkout(rig):
    runner = Runner(rig.repo / "state")
    with pytest.raises(ValueError, match="outside"):
        asyncio.run(runner.start(rig.pipeline, "Create greeting.txt", rig.repo, "main"))
    assert not git(rig.repo, "status", "--porcelain=v1")


def test_linked_checkout_head_is_resolved_without_writing_state_inside_it(rig):
    linked = rig.path / "linked"
    git(rig.repo, "worktree", "add", "-b", "linked", str(linked))
    git(linked, "commit", "--allow-empty", "-m", "linked-only commit")
    runner = Runner(linked / "state")
    with pytest.raises(ValueError, match="outside"):
        asyncio.run(runner.start(rig.pipeline, "Create greeting.txt", linked, "HEAD"))
    assert not git(linked, "status", "--porcelain=v1")

    run_id = asyncio.run(rig.runner().start(rig.pipeline, "Create greeting.txt", linked, "HEAD"))
    assert rig.resume(run_id)["state"] == "finished"
    assert rig.calls()[0].base_commit == git(linked, "rev-parse", "HEAD") != rig.base
