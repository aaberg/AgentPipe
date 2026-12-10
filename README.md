# AgentPipe

AgentPipe runs an OpenCode worker and a Claude Code reviewer in one dedicated Git worktree. The runner routes the results; the agents never launch each other. Approval returns the exact reviewed commit and worktree path. No merge is performed.

## Setup

- Use Python 3.11+, Git 2.38+ and [uv](https://docs.astral.sh/uv/) on a POSIX host. Run `uv sync` from this repository.
- Install [OpenCode v2](https://opencode.ai/docs/cli/) with `run --standalone` support. Use `opencode auth login` and configure a working default model for OpenCode. AgentPipe uses the normal local provider credentials and model selection, not per-project OpenCode configuration.
- Install [Claude Code](https://code.claude.com/docs/en/headless) 2.1.286 or newer. Set `ANTHROPIC_API_KEY` from your secret manager in the shell that launches AgentPipe (or configure one of Claude Code's documented cloud-provider credential paths). The reviewer uses `--bare`; Claude subscription login alone does not authenticate that mode. Keep credentials out of pipeline YAML, tasks, and prompts. AgentPipe does not log the subprocess environment.
- Configure a Git author name and email for the source repository. Use repositories you trust: worktrees and harness tool permissions are not OS sandboxes.

## Run and inspect

```sh
uv run agentpipe start --pipeline examples/implement-and-review.yaml \
  --repo /path/to/repository --revision HEAD --task 'Describe the change'
uv run agentpipe status <run-id>
uv run agentpipe resume <run-id>
```

The CLI prints the new run ID before launch and writes JSON status to stdout. State defaults to `${XDG_STATE_HOME:-$HOME/.local/state}/agentpipe`. To override it, place `--state-dir /path/to/state` before the subcommand and reuse that option on `status` and `resume`. Keep state outside the source checkout. Start and resume exit `2` when the run pauses (`status` still exits `0`). If a step has run, diagnostic files are under `<state-dir>/<run-id>/logs/<visit>/<attempt>/` when available. Run files can include tasks, model output, and diffs; keep the directory private.

The worker can edit the worktree and run a limited set of Git commands to inspect, stage, and commit. The reviewer gets the exact Git diff as input with no built-in tools or MCP access; it does not run tests or modify the delivery. Keep installed harnesses and any host-managed policy trusted. A rejection includes the reviewed commit and feedback; after the third worker visit a rejection pauses instead of launching a fourth worker. Execution errors pause instead of being treated as verdicts.

`resume` starts a saved ready visit without replaying accepted work. If the runner stopped during a subprocess, AgentPipe pauses unless it can prove that worktree creation completed for this run. It does not retry ambiguous attempts or override a paused run. Inspect the worktree and logs, then start a new run if needed. Edits to pipeline or prompt files apply only to new runs.

To add a step after approval, change `review.routes.approved` to `verify` and add this step to the example's `steps` mapping. It checks that the worktree is still clean and at the approved delivery before finishing.

```yaml
verify:
  action: git.verify_delivery
  workspace: prepare.workspace
  routes:
    verified: finish
```

## Verification

Deterministic tests use disposable Git repositories and do not require provider credentials:

```sh
uv run pytest -q tests
```

For a live first-pass rejection followed by approval, use both authenticated CLIs and a disposable copy of the pipeline:

```sh
scratch=$(mktemp -d)
cp -R examples "$scratch/example"
git init -b main "$scratch/repo"
git -C "$scratch/repo" config user.name 'AgentPipe example'
git -C "$scratch/repo" config user.email 'agentpipe@example.test'
git -C "$scratch/repo" commit --allow-empty -m 'Starting commit'
cat >> "$scratch/example/prompts/reviewer.md" <<'EOF'

Require greeting.txt to contain a second line exactly `reviewed`. If it is
missing, request that specific change. Approve once both lines are correct.
EOF
uv run agentpipe --state-dir "$scratch/state" start \
  --pipeline "$scratch/example/implement-and-review.yaml" \
  --repo "$scratch/repo" --revision HEAD \
  --task 'On the first visit create greeting.txt with one line: hello. On rework keep that line and apply the review feedback.'
```

The successful run should finish on the second review. Use the returned `workspace.path` and `approved_commit` in `git -C <workspace-path> show <approved-commit>:greeting.txt` to verify both lines. `git -C "$scratch/repo" status --porcelain` should be empty, and `git -C "$scratch/repo" worktree list` should show the original checkout and one run worktree. Inspect the two review logs to confirm the rejected and approved commit IDs.
