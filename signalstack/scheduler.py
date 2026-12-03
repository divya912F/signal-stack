"""Two independent automated processes per company — the weekly brief and the monthly Signal Stack audit — plus an
optional monitoring crawl between briefs. Schedules are persisted in the ``schedules`` table (survive restarts),
missed runs are caught up once, and every execution (and failure) is logged in ``runs`` and shown in the dashboard.

Runs in a background thread inside the web process (single instance guarded by a file lock). For hosts that sleep,
an external cron (e.g. the included GitHub Actions workflow) can call POST /cron/tick to drive the same logic.
"""
from __future__ import annotations

import calendar
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db, pipeline, profile, runs
from .config import settings

log = logging.getLogger(__name__)
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
KINDS = {"weekly_brief": "weekly", "monitor": "monitor", "monthly_audit": "monthly_audit"}


def _hhmm(s: str, default: str) -> tuple[int, int]:
    try:
        h, m = (s or default).split(":")
        return int(h), int(m)
    except ValueError:
        h, m = default.split(":")
        return int(h), int(m)


def compute_next(kind: str, cs: dict, after: datetime) -> datetime | None:
    tz = ZoneInfo(cs.get("timezone") or "UTC")
    local = after.astimezone(tz)
    if kind == "weekly_brief":
        h, m = _hhmm(cs.get("briefing_time"), "07:30")
        wd = DAYS.index((cs.get("briefing_day") or "mon")[:3].lower())
        cand = local.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=(wd - local.weekday()) % 7)
        if cand <= local:
            cand += timedelta(days=7)
        return cand.astimezone(timezone.utc)
    if kind == "monitor":
        hours = int(cs.get("monitor_every_hours") or 0)
        return (after + timedelta(hours=hours)) if hours > 0 else None
    if kind == "monthly_audit":
        h, m = _hhmm(cs.get("audit_time"), "06:00")
        day = int(cs.get("audit_day") or 1)
        y, mo = local.year, local.month
        for _ in range(3):
            d = min(day, calendar.monthrange(y, mo)[1])
            cand = local.replace(year=y, month=mo, day=d, hour=h, minute=m, second=0, microsecond=0)
            if cand > local:
                return cand.astimezone(timezone.utc)
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return None


def ensure_schedules(company_id: int, reset: bool = False) -> None:
    c = profile.get_company(company_id)
    now = datetime.now(timezone.utc)
    for kind in KINDS:
        row = db.q1("SELECT * FROM schedules WHERE company_id=? AND kind=?", [company_id, kind])
        nxt = compute_next(kind, c["settings"], now)
        nxt_s = nxt.replace(microsecond=0).isoformat() if nxt else None
        if not row:
            db.insert("schedules", {"company_id": company_id, "kind": kind, "enabled": 1 if nxt else 0,
                                    "next_run_at": nxt_s})
        elif reset:
            enabled = (1 if kind == "monitor" else row["enabled"]) if nxt else 0
            db.update("schedules", row["id"], {"next_run_at": nxt_s, "enabled": enabled})


def run_due(trigger: str = "scheduled", now: datetime | None = None) -> list[dict]:
    """Execute every due schedule once (synchronously, one at a time — gentle on free-tier limits)."""
    now = now or datetime.now(timezone.utc)
    executed = []
    due = db.q("SELECT s.*, c.stage FROM schedules s JOIN companies c ON c.id=s.company_id "
               "WHERE s.enabled=1 AND s.next_run_at IS NOT NULL AND s.next_run_at<=? "
               "ORDER BY CASE s.kind WHEN 'weekly_brief' THEN 0 WHEN 'monthly_audit' THEN 1 ELSE 2 END",
               [now.isoformat()])
    for sch in due:
        c = profile.get_company(sch["company_id"])
        if c["stage"] not in ("stack_built", "monitoring"):
            _advance(sch, c, now, "skipped: Signal Stack not built yet")
            continue
        if sch["kind"] == "monitor" and any(d["company_id"] == sch["company_id"] and d["kind"] == "weekly_brief" for d in due):
            _advance(sch, c, now, "skipped: weekly brief run includes a crawl")
            continue
        if runs.active(sch["company_id"]):
            db.update("schedules", sch["id"], {"next_run_at": (now + timedelta(minutes=10)).replace(microsecond=0).isoformat()})
            continue
        late = (now - datetime.fromisoformat(sch["next_run_at"])).total_seconds()
        _advance(sch, c, now, None)
        try:
            run, result = pipeline.start(KINDS[sch["kind"]], sch["company_id"], trigger=trigger, background=False)
            if late > 600:
                db.ex("UPDATE runs SET log = ? || log WHERE id=?",
                      [f"[catch-up] scheduled for {sch['next_run_at']} — ran {int(late // 60)} min late\n", run.id])
            status = (result or {}).get("status", "unknown")
        except Exception as e:  # even failures to start are recorded and shown
            r = runs.create(sch["company_id"], KINDS[sch["kind"]], trigger)
            db.update("runs", r.id, {"status": "failed", "error": str(e), "finished_at": db.now_iso(),
                                     "log": f"Scheduled run could not start: {e}\n", "started_at": db.now_iso()})
            status = "failed"
        db.update("schedules", sch["id"], {"last_status": status})
        executed.append({"company_id": sch["company_id"], "kind": sch["kind"], "status": status})
    _heartbeat()
    return executed


def _advance(sch: dict, c: dict, now: datetime, note: str | None) -> None:
    nxt = compute_next(sch["kind"], c["settings"], now)
    db.update("schedules", sch["id"], {"last_run_at": now.replace(microsecond=0).isoformat(),
                                       "next_run_at": nxt.replace(microsecond=0).isoformat() if nxt else None,
                                       **({"last_status": note} if note else {})})


def _heartbeat() -> None:
    try:
        (settings.data_dir / "scheduler.heartbeat").write_text(db.now_iso())
    except OSError:
        pass


def heartbeat() -> str | None:
    try:
        return (settings.data_dir / "scheduler.heartbeat").read_text().strip()
    except OSError:
        return None


_thread: threading.Thread | None = None
_lock_file = None


def start_background() -> bool:
    """Start the scheduler thread if this process wins the file lock."""
    global _thread, _lock_file
    if _thread and _thread.is_alive():
        return True
    try:
        import fcntl
    except ImportError:  # Windows: single process assumed
        fcntl = None
    if fcntl is not None:
        settings.ensure_dirs()
        _lock_file = open(settings.data_dir / "scheduler.lock", "w")
        try:
            fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.info("scheduler already running in another process")
            return False

    def loop():
        log.info("scheduler started (tick %ss)", settings.scheduler_tick_seconds)
        while True:
            try:
                run_due()
            except Exception:
                log.exception("scheduler tick failed")
            finally:
                db.close()
            time.sleep(settings.scheduler_tick_seconds)
    _thread = threading.Thread(target=loop, name="scheduler", daemon=True)
    _thread.start()
    return True
