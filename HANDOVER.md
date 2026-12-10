# AgentPipe v1 implementation handover

**Assignment:** Build a local CLI that takes a task and a Git repository, prepares one worktree, runs an OpenCode worker, and hands its committed work to a Claude Code reviewer. A rejection must return the feedback to the worker; approval must deliver the exact reviewed commit. The runner, not either agent, decides what starts next.

**Starting point:** [DESIGN.md](./DESIGN.md) contains the agreed YAML example and routing semantics. There is no runner or project scaffold yet. Ship the example as a runnable pipeline with both prompt files. Keep the design document current if implementation clarifies a contract.

## What to build

1. **Load a run.** Accept a pipeline file, task, repository, and starting Git revision. Resolve the revision to a commit and snapshot the definition and prompt contents before execution. Validate the start step, executor names, route targets, and workspace references before creating the worktree. `finish` is a destination, not an executor.
2. **Prepare the workspace.** Implement `git.create_worktree` as a registered Python action, not an agent prompt. Record the run-owned path and branch. Use that workspace as the subprocess working directory for both agents; never run the worker in the user's checkout. Rejection goes back to `work`, not to `prepare`.
3. **Run two real adapters.** Invoke `opencode run` and `claude -p` non-interactively. Keep invocation flags, permissions, timeouts, and output parsing in the adapters. Give the worker write access to its worktree and the reviewer read-only access to the delivery. Normalize results into a named outcome plus validated outputs. An exit code, transcript, or harness session ID is not a handoff.
4. **Route and persist.** Use Python, `asyncio`, Pydantic, and SQLite. Distinguish a logical visit from a process attempt. Commit the accepted result and the next ready visit, pause, or terminal state in one transaction. On resume, pick up a ready visit without replaying its accepted predecessor. If a process was in flight and its effects are uncertain, pause and report what needs inspection; do not promise exactly-once subprocess execution.
5. **Expose the result.** Provide a way to start a run, inspect its current step/visit and last outcome, and resume it by run ID. On success, report the approved commit and worktree path. On pause, report why, with the last revision and feedback if available. Include setup and invocation instructions, including how to authenticate both local CLIs without storing credentials in YAML or run logs.

## Handoff contract

| Producer | Required result | Consumer |
| --- | --- | --- |
| Prepare | `created` + run-owned `workspace` | Worker gets the task, starting commit, and workspace. |
| Worker | `delivered` + commit containing the work | Reviewer gets the original task, base commit, and delivered commit; review the diff between those commits. |
| Reviewer | `changes_requested` + reviewed commit + nonempty feedback | Worker gets the task, that revision, and the feedback in the same workspace. |
| Reviewer | `approved` + reviewed commit | Route to the configured successor; for `finish`, return that commit as the run result. |

Resolve and validate commit references. A verdict for a different commit than the current delivery is invalid. The reviewer must not change the delivery. Missing outputs, unknown outcomes, timeouts, and launch failures are execution errors: retain diagnostics and do not route them as rejections or approvals.

## Acceptance: prove the milestone

Use a disposable Git repository. Keep scheduler and crash-boundary tests deterministic; also exercise the installed OpenCode and Claude Code adapters end to end. A simulated adapter is not proof of the real handoff.

- **Rework and approval:** Show `prepare → work → review → work → review → finish`. Record one worktree, two worker visits, feedback tied to the first commit, and approval tied to the revised commit. Verify that the user's original checkout did not change. For a repeatable live exercise, give the reviewer a concrete requirement to request on the first pass, then check it on the revision.
- **Bounded loop:** With `max_visits: 3`, reject the third delivery. The run pauses with its feedback and commit; no fourth worker starts. An execution error is not another review round.
- **Invalid delivery:** Exercise a zero-exit worker with no revision, a rejection without feedback, and an approval for a stale commit. None schedules a successor.
- **Durable handoff:** In a variant of the example, route `approved` to a named downstream step rather than `finish`. Stop the runner after the approval transaction commits but before it launches that step. Resume: the downstream step runs once, neither agent is repeated, and the accepted commit is preserved. Edit a prompt before resuming to confirm the run still uses its snapshot.
- **Interrupted setup:** Stop after Git creates the worktree but before the action records `created`. Resume must verify ownership before reuse or pause if uncertain. It must not create a duplicate or claim an unrelated worktree.

Deliver the CLI, example pipeline and prompts, focused tests, and a short usage guide. Report the commands and results for the deterministic checks and live harness run separately. If a CLI or credentials are unavailable, name the missing prerequisite rather than claiming the live run passed.

**Not in v1:** parallel forks/joins, automatic merging, distributed workers, Temporal, a plugin system, a Mistral Vibe adapter, or a UI. Keep actions and harnesses behind separate registries so adding an executor does not change routing. Do not design fork/join YAML in this milestone.
