import argparse
import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import yaml

from .models import ExecutionError
from .runner import Runner


def _default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "state") / "agentpipe"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a local Git work-and-review pipeline.")
    parser.add_argument("--state-dir", type=Path, default=_default_state_dir(), help="override the run state directory")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="create and drive a new run")
    start.add_argument("--pipeline", type=Path, required=True)
    start.add_argument("--task", required=True)
    start.add_argument("--repo", type=Path, required=True)
    start.add_argument("--revision", required=True)
    for name, description in (("status", "inspect a run"), ("resume", "continue a saved run")):
        command = commands.add_parser(name, help=description)
        command.add_argument("run_id")
    return parser


async def _start(runner: Runner, args: argparse.Namespace) -> dict:
    run_id = await runner.start(args.pipeline, args.task, args.repo, args.revision)
    print(f"run_id: {run_id}", file=sys.stderr, flush=True)
    return await runner.resume(run_id)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    runner = Runner(args.state_dir)
    try:
        if args.command == "start":
            status = asyncio.run(_start(runner, args))
        elif args.command == "resume":
            status = asyncio.run(runner.resume(args.run_id))
        else:
            status = runner.status(args.run_id)
    except KeyboardInterrupt:
        print("interrupted; use status or resume with the run ID", file=sys.stderr)
        return 130
    except (ValueError, ExecutionError, OSError, sqlite3.Error, yaml.YAMLError) as exc:
        print(f"agentpipe: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 2 if status["state"] == "paused" and args.command != "status" else 0


if __name__ == "__main__":
    raise SystemExit(main())
