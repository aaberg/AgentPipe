import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .models import Result, Snapshot, Workspace


def _connect(path: Path, mode: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


class Store:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @classmethod
    def create(cls, path: Path, snapshot: Snapshot) -> None:
        db = _connect(path, "rwc")
        try:
            with db:
                db.executescript("""
                    CREATE TABLE run (
                        snapshot TEXT NOT NULL,
                        state TEXT NOT NULL,
                        reason TEXT,
                        last_outcome TEXT,
                        revision TEXT,
                        feedback TEXT,
                        feedback_commit TEXT,
                        approved_commit TEXT
                    );
                    CREATE TABLE visits (
                        id INTEGER PRIMARY KEY,
                        step TEXT NOT NULL,
                        state TEXT NOT NULL,
                        outcome TEXT,
                        outputs TEXT,
                        workspace TEXT
                    );
                    CREATE TABLE attempts (
                        visit_id INTEGER NOT NULL REFERENCES visits(id),
                        number INTEGER NOT NULL,
                        state TEXT NOT NULL,
                        reason TEXT,
                        PRIMARY KEY (visit_id, number)
                    );
                    """)
                db.execute("INSERT INTO run(snapshot, state) VALUES (?, 'active')", (snapshot.model_dump_json(),))
                db.execute("INSERT INTO visits(step, state) VALUES (?, 'ready')", (snapshot.pipeline.start,))
        finally:
            db.close()

    @classmethod
    @contextmanager
    def open(cls, path: Path, *, readonly: bool = False) -> Iterator["Store"]:
        db = _connect(path, "ro" if readonly else "rw")
        try:
            yield cls(db)
        finally:
            db.close()

    def run(self) -> sqlite3.Row:
        return self.db.execute(
            "SELECT state, reason, last_outcome, revision, feedback, feedback_commit, approved_commit FROM run"
        ).fetchone()

    def snapshot(self) -> Snapshot:
        row = self.db.execute("SELECT snapshot FROM run").fetchone()
        return Snapshot.model_validate_json(row[0])

    def latest_visit(self) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM visits ORDER BY id DESC LIMIT 1").fetchone()

    def attempt_number(self, visit_id: int) -> int:
        row = self.db.execute("SELECT max(number) FROM attempts WHERE visit_id = ?", (visit_id,)).fetchone()
        return row[0] or 0

    def workspace(self, step: str | None = None) -> Workspace | None:
        sql = "SELECT workspace FROM visits WHERE workspace IS NOT NULL"
        args = () if step is None else (step,)
        row = self.db.execute(sql + (" AND step = ?" if args else "") + " ORDER BY id DESC LIMIT 1", args).fetchone()
        return Workspace.model_validate_json(row[0]) if row else None

    def visit_count(self, step: str) -> int:
        return self.db.execute("SELECT count(*) FROM visits WHERE step = ?", (step,)).fetchone()[0]

    def start_attempt(self, visit_id: int, number: int) -> None:
        with self.db:
            self.db.execute("INSERT INTO attempts(visit_id, number, state) VALUES (?, ?, 'running')", (visit_id, number))
            self.db.execute("UPDATE visits SET state = 'running' WHERE id = ?", (visit_id,))

    def pause(self, visit_id: int, number: int, reason: str, *, interrupted: bool) -> None:
        with self.db:
            self.db.execute(
                "UPDATE attempts SET state = ?, reason = ? WHERE visit_id = ? AND number = ?",
                ("interrupted" if interrupted else "failed", reason, visit_id, number),
            )
            self.db.execute("UPDATE visits SET state = 'failed' WHERE id = ?", (visit_id,))
            self.db.execute("UPDATE run SET state = 'paused', reason = ?", (reason,))

    def accept(
        self,
        visit_id: int,
        number: int,
        result: Result,
        workspace: Workspace | None,
        target: str,
        pause: str | None,
        *,
        recovered: bool,
    ) -> None:
        state = "paused" if pause else "finished" if target == "finish" else "active"
        with self.db:
            self.db.execute(
                "UPDATE attempts SET state = ? WHERE visit_id = ? AND number = ?",
                ("recovered" if recovered else "accepted", visit_id, number),
            )
            self.db.execute(
                "UPDATE visits SET state = 'done', outcome = ?, outputs = ?, workspace = ? WHERE id = ?",
                (result.outcome, json.dumps(result.outputs), workspace.model_dump_json() if workspace else None, visit_id),
            )
            self.db.execute("UPDATE run SET state = ?, reason = ?, last_outcome = ?", (state, pause, result.outcome))
            if result.outcome == "delivered":
                self.db.execute("UPDATE run SET revision = ?, approved_commit = NULL", (result.outputs["commit"],))
            elif result.outcome == "changes_requested":
                self.db.execute(
                    "UPDATE run SET feedback = ?, feedback_commit = ?, approved_commit = NULL",
                    (result.outputs["feedback"], result.outputs["commit"]),
                )
            elif result.outcome == "approved":
                self.db.execute("UPDATE run SET approved_commit = ?", (result.outputs["commit"],))
            if state == "active":
                self.db.execute("INSERT INTO visits(step, state) VALUES (?, 'ready')", (target,))

    def status(self, run_id: str) -> dict:
        # Read all fields against a single snapshot, even during a route transaction.
        self.db.execute("BEGIN")
        try:
            run = self.run()
            visit = self.latest_visit()
            workspace = self.workspace()
            return {
                "run_id": run_id,
                "state": run["state"],
                "step": visit["step"],
                "visit": visit["id"],
                "visit_state": visit["state"],
                "attempt": self.attempt_number(visit["id"]) or None,
                "last_outcome": run["last_outcome"],
                "revision": run["revision"],
                "feedback": run["feedback"],
                "feedback_commit": run["feedback_commit"],
                "approved_commit": run["approved_commit"],
                "workspace": workspace.model_dump() if workspace else None,
                "reason": run["reason"],
            }
        finally:
            self.db.rollback()
