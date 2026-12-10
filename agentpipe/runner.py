import fcntl
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from .git import (
    create_worktree, recover_worktree, resolve_commit, resolve_start, validate_delivery, validate_review_workspace,
)
from .harnesses import run_claude, run_opencode
from .models import CommitOutput, Execution, ExecutionError, RejectionOutput, Result, Snapshot, Workspace, load_pipeline
from .store import Store


Handler = Callable[[Execution], Awaitable[Result]]


@dataclass(frozen=True)
class Executor:
    run: Handler
    outcomes: frozenset[str]
    recover: Handler | None = None
    workspace_outcomes: frozenset[str] = frozenset()
    reviews_delivery: bool = False
    requires_workspace: bool = False


async def verify_delivery(context: Execution) -> Result:
    await validate_review_workspace(context)
    return Result(outcome="verified", outputs={})


ACTIONS = {
    "git.create_worktree": Executor(
        create_worktree, frozenset({"created"}), recover_worktree, frozenset({"created"})
    ),
    "git.verify_delivery": Executor(verify_delivery, frozenset({"verified"}), requires_workspace=True),
}
HARNESSES = {
    "opencode": Executor(run_opencode, frozenset({"delivered"})),
    "claude-code": Executor(run_claude, frozenset({"approved", "changes_requested"}), reviews_delivery=True),
}


class Runner:
    def __init__(
        self,
        state_dir: Path,
        *,
        actions: Mapping[str, Executor] = ACTIONS,
        harnesses: Mapping[str, Executor] = HARNESSES,
    ):
        self.state_dir = state_dir.expanduser().resolve()
        self.actions = actions
        self.harnesses = harnesses

    async def start(self, pipeline_file: Path, task: str, repository: Path, revision: str) -> str:
        if not task.strip():
            raise ValueError("task must not be blank")
        pipeline, prompts = load_pipeline(
            pipeline_file.expanduser().resolve(),
            {name: executor.workspace_outcomes for name, executor in self.actions.items()},
            set(self.harnesses),
        )
        for name, step in pipeline.steps.items():
            if step.action and self.actions[step.action].requires_workspace and not step.workspace:
                raise ValueError(f"{name}: {step.action} requires a workspace")
        root, base = await resolve_start(str(repository.expanduser().resolve()), revision, self.state_dir)
        snapshot = Snapshot(pipeline=pipeline, prompts=prompts, task=task, repository=root, base_commit=base)
        run_id = uuid4().hex
        run_dir = self.state_dir / run_id
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_dir.mkdir(mode=0o700)
        Store.create(run_dir / "run.sqlite3", snapshot)
        return run_id

    def _run_dir(self, run_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("invalid run ID")
        run_dir = self.state_dir / run_id
        if not (run_dir / "run.sqlite3").is_file():
            raise ValueError(f"run not found: {run_id}")
        return run_dir

    def status(self, run_id: str) -> dict:
        with Store.open(self._run_dir(run_id) / "run.sqlite3", readonly=True) as store:
            return store.status(run_id)

    async def resume(self, run_id: str) -> dict:
        run_dir = self._run_dir(run_id)
        with (run_dir / "runner.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ExecutionError(f"run {run_id} already has an active runner; use status to inspect it") from exc
            with Store.open(run_dir / "run.sqlite3") as store:
                await self._drive(store, run_id, run_dir)
                return store.status(run_id)

    async def _drive(self, store: Store, run_id: str, run_dir: Path) -> None:
        snapshot = store.snapshot()
        while (run := store.run())["state"] == "active":
            visit = store.latest_visit()
            step = snapshot.pipeline.steps[visit["step"]]
            executor = self.actions[step.action] if step.action else self.harnesses[step.harness]
            number = store.attempt_number(visit["id"])
            interrupted = visit["state"] == "running"
            if not interrupted:
                number += 1
                store.start_attempt(visit["id"], number)
            context = Execution(
                run_id=run_id,
                repository=snapshot.repository,
                base_commit=snapshot.base_commit,
                task=snapshot.task,
                run_dir=str(run_dir),
                step_name=visit["step"],
                visit_id=visit["id"],
                attempt=number,
                prompt=snapshot.prompts.get(visit["step"]),
                workspace=store.workspace(step.workspace.split(".", 1)[0]) if step.workspace else None,
                revision=run["revision"],
                feedback=run["feedback"] if run["feedback_commit"] == run["revision"] else None,
            )
            try:
                if interrupted:
                    if executor.recover is None:
                        raise ExecutionError("process effects are uncertain; inspect the worktree and attempt logs before proceeding")
                    raw = await executor.recover(context)
                else:
                    if executor.reviews_delivery:
                        await validate_review_workspace(context)
                    raw = await executor.run(context)
                    if executor.reviews_delivery:
                        await validate_review_workspace(context)
                result = Result.model_validate(raw)
                if result.outcome not in executor.outcomes or result.outcome not in step.routes:
                    raise ExecutionError(f"unexpected or unrouted outcome: {result.outcome!r}")
                result, workspace = await _validate_outputs(context, executor, result)
                target = step.routes[result.outcome]
                approved = result.outcome == "approved" or (
                    run["approved_commit"] is not None and result.outcome not in {"delivered", "changes_requested"}
                )
                if target == "finish" and not approved:
                    raise ExecutionError("finish requires an approved commit")
            except (ExecutionError, ValidationError, OSError, UnicodeError) as exc:
                details = str(exc)
                if isinstance(exc, ValidationError):
                    details = "; ".join(
                        f"{'.'.join(map(str, error['loc'])) or 'result'}: {error['msg']}"
                        for error in exc.errors(include_url=False, include_context=False, include_input=False)
                    )
                failure = "interrupted attempt" if interrupted else "execution error"
                reason = f"{context.step_name} visit {context.visit_id}, attempt {number}: {failure}: {details}"
                store.pause(context.visit_id, number, reason, interrupted=interrupted)
                return
            pause = _visit_limit(snapshot, store, target)
            store.accept(context.visit_id, number, result, workspace, target, pause, recovered=interrupted)


def _visit_limit(snapshot: Snapshot, store: Store, target: str) -> str | None:
    if target != "finish":
        limit = snapshot.pipeline.steps[target].max_visits
        if limit is not None and store.visit_count(target) >= limit:
            return f"{target} reached max_visits: {limit}; no further visit was scheduled"
    return None


async def _validate_outputs(
    context: Execution, executor: Executor, result: Result
) -> tuple[Result, Workspace | None]:
    outcome = result.outcome
    if outcome in executor.workspace_outcomes:
        workspace = Workspace.model_validate(result.outputs.get("workspace"))
        return Result(outcome=outcome, outputs={"workspace": workspace.model_dump()}), workspace
    if outcome == "delivered":
        output = CommitOutput.model_validate(result.outputs)
        commit = await validate_delivery(context, output.commit)
        return Result(outcome=outcome, outputs={"commit": commit}), None
    if outcome in {"approved", "changes_requested"}:
        output = (RejectionOutput if outcome == "changes_requested" else CommitOutput).model_validate(result.outputs)
        if context.workspace is None or context.revision is None:
            raise ExecutionError("no delivery to review")
        commit = await resolve_commit(context.workspace.path, output.commit)
        if commit != context.revision:
            raise ExecutionError(f"verdict names {commit}, but current delivery is {context.revision}")
        outputs = output.model_dump()
        outputs["commit"] = commit
        return Result(outcome=outcome, outputs=outputs), None
    return result, None
