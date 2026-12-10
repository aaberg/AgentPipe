import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .models import Execution, ExecutionError, Result, Workspace


def _git_environment() -> dict[str, str]:
    # Git must use the requested repository, not a caller's Git variables or credentials.
    return {
        **{
            key: os.environ[key]
            for key in ("PATH", "HOME", "XDG_CONFIG_HOME", "TMPDIR", "SYSTEMROOT")
            if key in os.environ
        },
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
    }


def _git_failure(
    context: Execution | None, repository: Path, command: str, reason: str, stderr: bytes
) -> ExecutionError:
    message = f"Git {command} {reason} in {str(repository)!r}"
    if context is not None:
        log = Path(context.run_dir) / "logs" / str(context.visit_id) / str(context.attempt) / "git.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("ab") as stream:
                stream.write(os.fsencode(message) + b"\n")
                if stderr:
                    stream.write(stderr)
                    if not stderr.endswith(b"\n"):
                        stream.write(b"\n")
        except OSError as exc:
            message += f" (could not write Git diagnostics: {exc.strerror})"
        else:
            message += f" (see {log})"
    return ExecutionError(message)


async def _git(
    repository: Path,
    *args: str,
    context: Execution | None = None,
    accepted: tuple[int, ...] = (0,),
) -> tuple[int, bytes]:
    try:
        process = await asyncio.create_subprocess_exec(
            "git", "-C", str(repository),
            "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
            *args,
            env=_git_environment(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, ValueError) as exc:
        raise _git_failure(context, repository, args[0], "could not start", os.fsencode(str(exc))) from exc
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()
        raise
    status = process.returncode
    if status not in accepted:
        raise _git_failure(context, repository, args[0], f"failed (exit {status})", stderr)
    return status, stdout


def _real_path(path: str | Path) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExecutionError(f"Could not resolve path {str(path)!r}: {exc}") from exc


@dataclass(frozen=True)
class _Worktree:
    path: Path
    branch: str | None
    bare: bool
    unavailable: bool


async def _worktrees(repository: Path, context: Execution | None = None) -> list[_Worktree]:
    _, output = await _git(repository, "worktree", "list", "--porcelain", "-z", context=context)
    worktrees = []
    for record in output.split(b"\0\0"):
        if not record:
            continue
        fields = dict(field.split(b" ", 1) if b" " in field else (field, b"") for field in record.split(b"\0"))
        path = fields.get(b"worktree")
        if not path or not Path(os.fsdecode(path)).is_absolute():
            raise ExecutionError(f"Git returned an invalid worktree registration in {str(repository)!r}")
        branch = fields.get(b"branch")
        worktrees.append(_Worktree(
            path=Path(os.fsdecode(path)),
            branch=os.fsdecode(branch) if branch is not None else None,
            bare=b"bare" in fields,
            unavailable=b"locked" in fields or b"prunable" in fields,
        ))
    if not worktrees:
        raise ExecutionError(f"Git returned no worktree registrations in {str(repository)!r}")
    return worktrees


async def resolve_start(repository: str, revision: str, state_dir: Path) -> tuple[str, str]:
    path = _real_path(repository)
    worktrees = await _worktrees(path)
    if any(state_dir.is_relative_to(_real_path(tree.path)) for tree in worktrees):
        raise ValueError("state directory must be outside the source repository and its checkouts")
    return str(_real_path(worktrees[0].path)), await _resolve_commit(path, revision)


async def _resolve_commit(repository: Path, revision: str, context: Execution | None = None) -> str:
    _, output = await _git(
        repository, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}", context=context
    )
    return os.fsdecode(output.removesuffix(b"\n"))


async def resolve_commit(repository: str, revision: str) -> str:
    return await _resolve_commit(_real_path(repository), revision)


def _location(context: Execution) -> tuple[Path, Path, Workspace]:
    repository = _real_path(context.repository)
    run_dir = _real_path(context.run_dir)
    path = run_dir / "worktree"
    return repository, run_dir / ".worktree-intent.json", Workspace(
        path=str(path), branch=f"agentpipe/{context.run_id}"
    )


def _intent(context: Execution, repository: Path, workspace: Workspace) -> bytes:
    return json.dumps({
        "run_id": context.run_id,
        "visit_id": context.visit_id,
        "repository": str(repository),
        "base_commit": context.base_commit,
        "workspace": workspace.model_dump(),
    }).encode("ascii") + b"\n"


def _record_intent(path: Path, intent: bytes) -> None:
    # No Git mutation until the exclusive intent file and its directory entry are durable.
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(intent)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise ExecutionError(f"Could not record exclusive worktree intent: {exc}") from exc


def _require_intent(path: Path, expected: bytes) -> None:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            recorded = stream.read(len(expected) + 1)
    except OSError as exc:
        raise ExecutionError("Interrupted worktree creation has no readable intent; inspect before retrying") from exc
    if recorded != expected:
        raise ExecutionError("Interrupted worktree creation does not match its recorded intent")


async def _source_worktrees(repository: Path, context: Execution) -> list[_Worktree]:
    worktrees = await _worktrees(repository, context)
    if _real_path(worktrees[0].path) != repository:
        raise ExecutionError(f"The source repository no longer matches {str(repository)!r}")
    return worktrees


def _reject_nested_target(path: Path, worktrees: list[_Worktree]) -> None:
    for worktree in worktrees:
        if not worktree.bare and path != worktree.path and path.is_relative_to(_real_path(worktree.path)):
            raise ExecutionError(f"Worktree target {str(path)!r} is inside an existing checkout")


async def _common_directory(repository: Path, context: Execution) -> Path:
    _, output = await _git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir", context=context)
    return _real_path(os.fsdecode(output.removesuffix(b"\n")))


async def _workspace_head(
    context: Execution, repository: Path, workspace: Workspace, worktrees: list[_Worktree], *, clean: bool = False
) -> str:
    path = Path(workspace.path)
    ref = f"refs/heads/{workspace.branch}"
    registrations = [entry for entry in worktrees[1:] if entry.path == path or entry.branch == ref]
    if (
        len(registrations) != 1
        or registrations[0].path != path
        or registrations[0].branch != ref
        or registrations[0].unavailable
    ):
        raise ExecutionError(f"Could not verify the source worktree registration for {str(path)!r}")
    if not path.is_dir() or _real_path(path) != path:
        raise ExecutionError(f"The registered worktree is missing or redirected: {str(path)!r}")
    _, top = await _git(path, "rev-parse", "--show-toplevel", context=context)
    if Path(os.fsdecode(top.removesuffix(b"\n"))) != path or (
        await _common_directory(path, context) != await _common_directory(repository, context)
    ):
        raise ExecutionError(f"The workspace does not belong to the source repository: {str(path)!r}")
    _, branch = await _git(path, "symbolic-ref", "--quiet", "HEAD", context=context, accepted=(0, 1))
    if os.fsdecode(branch.removesuffix(b"\n")) != ref:
        raise ExecutionError(f"The workspace must remain on branch {workspace.branch!r}")
    if clean:
        _, status = await _git(
            path, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=none",
            context=context,
        )
        if status:
            raise ExecutionError("The worktree has tracked or untracked changes; inspect it before proceeding")
    return await _resolve_commit(path, "HEAD", context)


async def _created(
    context: Execution, repository: Path, workspace: Workspace
) -> Result:
    worktrees = await _source_worktrees(repository, context)
    _reject_nested_target(Path(workspace.path), worktrees)
    if await _workspace_head(context, repository, workspace, worktrees, clean=True) != context.base_commit:
        raise ExecutionError("The prepared worktree is no longer at the starting commit")
    return Result(outcome="created", outputs={"workspace": workspace.model_dump()})


async def create_worktree(context: Execution) -> Result:
    repository, intent, workspace = _location(context)
    path = Path(workspace.path)
    worktrees = await _source_worktrees(repository, context)
    _reject_nested_target(path, worktrees)
    ref = f"refs/heads/{workspace.branch}"
    if os.path.lexists(path) or any(entry.path == path or entry.branch == ref for entry in worktrees):
        raise ExecutionError("The run worktree path or branch is already in use; refusing to claim it")
    exists, _ = await _git(repository, "show-ref", "--verify", "--quiet", ref, context=context, accepted=(0, 1))
    if exists == 0:
        raise ExecutionError(f"The run branch {workspace.branch!r} already exists; refusing to claim it")
    if await _resolve_commit(repository, context.base_commit, context) != context.base_commit:
        raise ExecutionError("Worktree creation requires the exact starting commit")
    _record_intent(intent, _intent(context, repository, workspace))
    await _git(
        repository, "worktree", "add", "--quiet", "-b", workspace.branch, "--", workspace.path, context.base_commit,
        context=context,
    )
    return await _created(context, repository, workspace)


async def recover_worktree(context: Execution) -> Result:
    repository, intent, workspace = _location(context)
    _require_intent(intent, _intent(context, repository, workspace))
    # Never start Git creation on recovery, even when only the intent is present.
    return await _created(context, repository, workspace)


async def _current_workspace(context: Execution, *, clean: bool = False) -> tuple[Path, str]:
    workspace = context.workspace
    if workspace is None:
        raise ExecutionError("The step requires a prepared worktree")
    repository = _real_path(context.repository)
    worktrees = await _source_worktrees(repository, context)
    return Path(workspace.path), await _workspace_head(context, repository, workspace, worktrees, clean=clean)


async def validate_delivery(context: Execution, revision: str) -> str:
    path, head = await _current_workspace(context, clean=True)
    commit = await _resolve_commit(path, revision, context)
    if commit != head:
        raise ExecutionError("The delivered commit must be the current worktree HEAD")
    previous = context.revision if context.revision is not None else context.base_commit
    if commit == previous:
        raise ExecutionError("The delivery did not advance beyond the previous revision or starting commit")
    ancestor, _ = await _git(
        path, "merge-base", "--is-ancestor", "--", previous, commit, context=context, accepted=(0, 1)
    )
    if ancestor == 1:
        raise ExecutionError("The delivery is not based on the previous revision or starting commit")
    return commit


async def validate_review_workspace(context: Execution) -> None:
    _, head = await _current_workspace(context, clean=True)
    if context.revision is None or head != context.revision:
        raise ExecutionError("The review worktree must remain at the delivered commit")
