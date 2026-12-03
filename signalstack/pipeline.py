"""Pipeline orchestration shared by the dashboard, the scheduler and the CLI."""
from __future__ import annotations

from typing import Callable

from . import analysis, audit, brief, crawler, discovery, internal, research, runs
from .runs import Run


def _research(cid: int) -> Callable[[Run], dict]:
    return lambda run: research.run_research(cid, run)


def _build(cid: int, auto_approve: bool) -> Callable[[Run], dict]:
    return lambda run: discovery.build_stack(cid, run, auto_approve=auto_approve)


def _monitor(cid: int) -> Callable[[Run], dict]:
    def fn(run: Run) -> dict:
        stats = crawler.crawl_company(cid, run)
        stats.update(analysis.analyse_company(cid, run))
        return stats
    return fn


def _weekly(cid: int) -> Callable[[Run], dict]:
    def fn(run: Run) -> dict:
        from . import db
        n = db.q1("SELECT COUNT(*) n FROM sources WHERE company_id=? AND status='approved' AND kind!='upload'", [cid])["n"]
        if n == 0:
            raise RuntimeError("No approved sources yet. Open Source Manager and click 'Approve all recommended' "
                               "(or build the Signal Stack first), then run again. No brief was generated.")
        run.log("Step 1/4 — checking approved sources")
        stats = crawler.crawl_company(cid, run)
        run.log("Step 2/4 — analysing new information")
        stats.update(analysis.analyse_company(cid, run))
        run.log("Step 3/4 — generating the Monday Morning Brief")
        bid = brief.generate(cid, run)
        run.log("Step 4/4 — delivery")
        try:
            run.log(brief.deliver(bid))
        except Exception as e:
            run.warn(f"Brief saved but e-mail delivery failed: {e}")
        stats["brief_id"] = bid
        return stats
    return fn


def _brief_only(cid: int) -> Callable[[Run], dict]:
    return lambda run: {"brief_id": brief.generate(cid, run)}


def _monthly(cid: int) -> Callable[[Run], dict]:
    return lambda run: {"audit_id": audit.monthly_audit(cid, run)}


def _reassess(cid: int) -> Callable[[Run], dict]:
    return lambda run: {"audit_id": audit.reassess(cid, run)}


def _ingest(cid: int, upload_id: int) -> Callable[[Run], dict]:
    return lambda run: internal.ingest_upload(cid, upload_id, run)


JOBS = {
    "research": _research, "discovery": _build, "monitor": _monitor, "weekly": _weekly, "brief": _brief_only,
    "monthly_audit": _monthly, "reassess": _reassess, "ingest": _ingest,
}


def start(kind: str, company_id: int, *args, trigger: str = "manual", background: bool = True) -> tuple[Run, dict | None]:
    busy = runs.active(company_id, ("research", "discovery", "monitor", "weekly", "brief", "monthly_audit", "reassess"))
    if busy and kind != "ingest":
        raise RuntimeError(f"A {busy['kind']} run (#{busy['id']}) is already in progress for this company")
    run = runs.create(company_id, kind, trigger)
    fn = JOBS[kind](company_id, *args)
    if background:
        runs.start_background(run, fn)
        return run, None
    return run, runs.execute(run, fn)
