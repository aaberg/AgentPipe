# AgentPipe design

AgentPipe runs a task through a user-defined workflow on one computer. A step does work and delivers a result; the runner validates that result and starts the next step. Agents do not launch each other. See [the usage guide](README.md) for the local CLI and example pipeline.

## Authoring a pipeline

Keep three things separate: the **pipeline** defines who runs and where each outcome goes; a **prompt file** defines how an agent does its job; the **run input** supplies the actual task, repository, and starting revision. Snapshot the pipeline and prompts at run start so an edit takes effect on the next run, not halfway through a review loop.

```yaml
name: implement-and-review
start: prepare

steps:
  prepare:
    action: git.create_worktree
    routes:
      created: work

  work:
    harness: opencode
    instructions: prompts/worker.md
    workspace: prepare.workspace
    max_visits: 3
    routes:
      delivered: review

  review:
    harness: claude-code
    instructions: prompts/reviewer.md
    workspace: prepare.workspace
    routes:
      changes_requested: work
      approved: finish
```

Each step has exactly one executor: `harness` for an agent or `action` for ordinary code. `routes` maps named outcomes to step names; `finish` is a reserved terminal destination. Instruction paths are relative to the pipeline file. `prepare.workspace` refers to the `workspace` output of `prepare` in this run; it is not shell interpolation. The runner sets the working directory for each subprocess rather than changing its own.

To swap reviewers, change `review.harness`. To change the review criteria, edit `prompts/reviewer.md`. Neither change requires editing the worker or the routing logic.

## What counts as a delivery

Both executor types return a **named outcome and outputs**. A process exiting successfully is not itself a delivery. Validate the required outputs and the outcome against the step’s routes before advancing. Keep logs for diagnosis; do not infer a verdict by searching a transcript for “approved.”

| Outcome in the example | Handoff |
| --- | --- |
| `created` | The action returns the worktree location. The worker starts there with the original task and starting revision. |
| `delivered` | The worker supplies the exact revision containing its work. The reviewer gets the task, starting revision, and delivered revision so it can inspect the change. |
| `changes_requested` | The review identifies the reviewed revision and supplies actionable feedback. The worker revises that work in the existing worktree. |
| `approved` | The reviewed revision becomes the run’s output. Approval applies to that revision, not whatever happens to be at the branch tip later. |

A reviewer inspects the delivery without modifying it. Handoffs use artifacts such as Git revisions or files, not private conversation history; the next agent may use a different harness entirely.

**A revision is not a retry.** A rejection is a successful review that schedules another visit to `work`. `max_visits: 3` permits the initial visit and two revisions. If the third delivery is rejected, pause with the revision and feedback; never silently approve or start a fourth visit. A crash or malformed delivery does not follow a normal route. Retrying an interrupted attempt, when safe, is part of the same visit.

## Code actions

Start with a registry of named Python functions. `git.create_worktree` creates a worktree from the run’s starting revision. It is an explicit step because its position matters: rework returns to `work`, not `prepare`. Another useful action would be a test runner: a completed test run can return `passed` or `failed` with a report; failure to *launch* the test command is an execution error, not a test verdict.

`git.verify_delivery` is an optional post-approval action. It checks that the worktree is still clean and at the delivered commit, then returns `verified`. Finishing a run requires an accepted approval, whether it routes directly to `finish` or to a later step.

Use a step when moving, skipping, or repeating an operation changes the workflow. Capturing logs and recording completion are always the runner’s job. There is no need for a plugin framework or inline shell language to add the first actions.

## Local runner and recovery

Use a Python CLI with `asyncio` to supervise subprocesses, Pydantic to validate definitions and results, SQLite for run state, and Git or files for artifacts. A harness adapter owns invocation, permissions, timeout handling, and result parsing for one CLI. The first pair is [OpenCode](https://opencode.ai/docs/cli/) (`opencode run`) and [Claude Code](https://code.claude.com/docs/en/headless) (`claude -p`); [Mistral Vibe](https://github.com/mistralai/mistral-vibe/blob/main/docs/programmatic-mode.md) is another candidate. Harness-specific flags stay out of routing logic. No separate queue or Temporal service is needed for the single-host design.

Record the accepted outcome, its artifact references, and the next ready visit (or terminal state) **in one SQLite transaction**. After restart, launch pending work without repeating an accepted delivery. That transaction cannot roll back an external command: Git may have created the worktree just before the runner stopped. Derive its path and branch from the run ID and verify ownership before reuse. If an interrupted attempt’s effects cannot be established, pause for inspection rather than rerunning it blindly.

A paused run remains inspectable; `resume` does not bypass a visit limit, retry an execution error, or relaunch an agent whose prior effects are uncertain. A run's definition and prompts come from its stored snapshot, not from disk on resume.

## Parallel branches: intended behavior

A fork starts independent branches; each may contain its own work–review loop and visit counts. An approved branch stays finished while another revises. Give parallel writers separate worktrees. A join waits for every required branch from that fork and passes their approved artifact references onward; the join itself does not merge code or resolve conflicts. Make integration and combined tests explicit subsequent steps.

Fork/join syntax and execution are outside the first milestone.
