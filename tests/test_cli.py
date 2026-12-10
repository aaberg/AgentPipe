import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "implement-and-review.yaml"


def test_cli_preserves_launch_error_for_status_and_resume(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    git = shutil.which("git")
    (binaries / "git").symlink_to(git)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([git, "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        [git, "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
         "commit", "--allow-empty", "-m", "base"],
        check=True, capture_output=True,
    )
    state = tmp_path / "state"

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "agentpipe.cli", "--state-dir", str(state), *args],
            env={**os.environ, "PATH": str(binaries)}, capture_output=True, text=True, timeout=5,
        )

    started = cli("start", "--pipeline", str(EXAMPLE), "--repo", str(repo), "--revision", "main", "--task", "Add a file")
    assert started.returncode == 2, started.stderr
    paused = json.loads(started.stdout)
    run_id = paused["run_id"]
    assert run_id in started.stderr
    assert paused["state"] == "paused" and paused["step"] == "work"
    assert paused["last_outcome"] == "created" and paused["approved_commit"] is None
    assert "execution error" in paused["reason"] and "opencode" in paused["reason"].lower()
    inspected = cli("status", run_id)
    assert inspected.returncode == 0 and json.loads(inspected.stdout) == paused
    resumed = cli("resume", run_id)
    assert resumed.returncode == 2 and json.loads(resumed.stdout) == paused
