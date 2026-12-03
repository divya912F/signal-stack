"""Run tracking: every pipeline execution (manual or scheduled) is a row in ``runs`` with a live log."""
from __future__ import annotations

import logging
import threading
import traceback
from typing import Callable

from . import db

log = logging.getLogger(__name__)


class Run:
    def __init__(self, run_id: int):
        self.id = run_id
        self.warnings: list[str] = []
        self.stats: dict = {}

    def log(self, msg: str) -> None:
        line = f"[{db.now_iso()[11:19]}] {msg}"
        log.info("run %s: %s", self.id, msg)
        db.ex("UPDATE runs SET log = log || ? , progress=? WHERE id=?", [line + "\n", msg[:200], self.id])

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        self.log("WARNING: " + msg)

    def stat(self, key: str, inc: int = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + inc


def create(company_id: int | None, kind: str, trigger: str = "manual") -> Run:
    import os
    rid = db.insert("runs", {"company_id": company_id, "kind": kind, "trigger": trigger, "status": "queued",
                             "pid": os.getpid(), "created_at": db.now_iso()})
    return Run(rid)


def active(company_id: int, kinds: tuple[str, ...] | None = None) -> dict | None:
    sql = "SELECT * FROM runs WHERE company_id=? AND status IN ('queued','running')"
    params: list = [company_id]
    if kinds:
        sql += f" AND kind IN ({','.join('?' for _ in kinds)})"
        params += list(kinds)
    return db.q1(sql + " ORDER BY id DESC", params)


def execute(run: Run, fn: Callable[[Run], dict | None]) -> dict:
    db.update("runs", run.id, {"status": "running", "started_at": db.now_iso()})
    try:
        result = fn(run) or {}
        run.stats.update(result if isinstance(result, dict) else {})
        status = "partial" if run.warnings else "success"
        db.update("runs", run.id, {"status": status, "finished_at": db.now_iso(), "stats_json": db.jdump(run.stats),
                                   "progress": "Finished" + (f" with {len(run.warnings)} warning(s)" if run.warnings else "")})
        return {"status": status, **run.stats}
    except Exception as e:
        tb = traceback.format_exc()
        log.exception("run %s failed", run.id)
        db.ex("UPDATE runs SET log = log || ?, status='failed', finished_at=?, error=?, stats_json=?, progress=? WHERE id=?",
              [f"ERROR: {e}\n", db.now_iso(), tb[-4000:], db.jdump(run.stats), f"Failed: {str(e)[:180]}", run.id])
        return {"status": "failed", "error": str(e)}


def start_background(run: Run, fn: Callable[[Run], dict | None]) -> threading.Thread:
    def target():
        try:
            execute(run, fn)
        finally:
            db.close()
    t = threading.Thread(target=target, name=f"run-{run.id}", daemon=True)
    t.start()
    return t
