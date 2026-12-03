"""Signal Stack health: monthly audit and context-change reassessment."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

from . import db, discovery, fetch, llm, profile
from .runs import Run
from .textutil import similarity


# ---------------------------------------------------------------- monthly audit
def relevance_trend(source_id: int) -> dict:
    """Share of triaged items judged relevant (>=3/5) in the last 30 days vs. 30–120 days ago."""
    now = datetime.now(timezone.utc)
    recent_cut, prior_cut = (now - timedelta(days=30)).isoformat(), (now - timedelta(days=120)).isoformat()
    rows = db.q("SELECT discovered_at, triage_json FROM records WHERE source_id=? AND triage_json IS NOT NULL "
                "AND discovered_at>=?", [source_id, prior_cut])
    rec = [(db.jload(r["triage_json"], {}) or {}).get("relevance", 0) >= 3 for r in rows if r["discovered_at"] >= recent_cut]
    pri = [(db.jload(r["triage_json"], {}) or {}).get("relevance", 0) >= 3 for r in rows if r["discovered_at"] < recent_cut]
    return {"recent": sum(rec) / len(rec) if rec else 0.0, "recent_n": len(rec),
            "prior": sum(pri) / len(pri) if pri else 0.0, "prior_n": len(pri)}


def monthly_audit(company_id: int, run: Run, discover_new: bool = True) -> int:
    srcs = db.q("SELECT * FROM sources WHERE company_id=? AND status='approved' AND kind!='upload'", [company_id])
    now = datetime.now(timezone.utc)
    findings: list[dict] = []
    run.log(f"Auditing {len(srcs)} approved sources")
    for s in srcs:
        cand = {"kind": s["kind"], "url": s["url"], "query": s["query"],
                "meta": (db.jload(s["probe_json"], {}) or {}).get("meta", {})}
        p = discovery.probe(cand)
        db.insert("source_checks", {"source_id": s["id"], "run_id": run.id, "checked_at": db.now_iso(),
                                    "http_status": p.get("http"), "ok": int(p["ok"]), "items_seen": p.get("items", 0),
                                    "items_new": 0, "note": "audit probe" + (f": {p['note']}" if p.get("note") else "")})
        if p["blocked"]:
            findings.append({"source_id": s["id"], "issue": "blocked", "action": "remove",
                             "detail": "robots.txt now disallows crawling this URL"})
            db.update("sources", s["id"], {"health": "blocked"})
            continue
        if not p["ok"]:
            dead = p.get("http") in (404, 410) or s["consecutive_failures"] >= 2
            findings.append({"source_id": s["id"], "issue": "dead" if dead else "failing",
                             "action": "remove" if dead else "review",
                             "detail": f"Not reachable: {p.get('note') or p.get('http')} "
                                       f"({s['consecutive_failures']} consecutive failed crawls)"})
            db.update("sources", s["id"], {"health": "dead" if dead else "failing",
                                           "consecutive_failures": s["consecutive_failures"] + 1})
            continue
        latest = p.get("latest") or s["last_new_item_at"]
        try:
            age = (now - datetime.fromisoformat(latest)).days if latest else None
        except ValueError:
            age = None
        if s["kind"] != "web" and (age is None or age > 45):
            findings.append({"source_id": s["id"], "issue": "inactive", "action": "review",
                             "detail": f"No new items for {age if age is not None else 'an unknown number of'} days"})
            db.update("sources", s["id"], {"health": "stale"})
        else:
            db.update("sources", s["id"], {"health": "ok", "consecutive_failures": 0})
        trend = relevance_trend(s["id"])
        if trend["recent_n"] >= 5 and trend["prior_n"] >= 5 and trend["prior"] >= 0.3 and trend["recent"] <= trend["prior"] * 0.5:
            findings.append({"source_id": s["id"], "issue": "declining_relevance", "action": "review",
                             "detail": f"Relevant share fell from {trend['prior']:.0%} ({trend['prior_n']} items, 30–120 days ago) "
                                       f"to {trend['recent']:.0%} ({trend['recent_n']} items, last 30 days)"})
        elif s["items_total"] >= 8 and s["items_relevant"] / max(s["items_total"], 1) < 0.15:
            findings.append({"source_id": s["id"], "issue": "low_relevance", "action": "remove",
                             "detail": f"Only {s['items_relevant']} of {s['items_total']} collected items were relevant "
                                       f"({100 * s['items_relevant'] / s['items_total']:.0f}%)"})
    # duplicates
    for i, a in enumerate(srcs):
        for b in srcs[i + 1:]:
            same_url = fetch.normalize_url(a["url"]) == fetch.normalize_url(b["url"]) and (a["query"] or "") == (b["query"] or "")
            same_query = a["kind"] == b["kind"] == "news" and similarity(a["query"], b["query"]) > 0.85
            if same_url or same_query:
                worse = a if (a["score"] or 0) < (b["score"] or 0) else b
                better = b if worse is a else a
                findings.append({"source_id": worse["id"], "issue": "duplicate", "action": "remove",
                                 "detail": f"Duplicates “{better['name']}”"})
    added: list[int] = []
    if discover_new:
        run.log("Looking for new sources")
        before = {s["id"] for s in db.q("SELECT id FROM sources WHERE company_id=?", [company_id])}
        try:
            discovery.evaluate_and_store(company_id, discovery.customer_candidates(company_id, run) +
                                         discovery.market_candidates(company_id, run), run, origin="audit")
        except Exception as e:  # discovery problems should not hide health findings
            run.warn(f"New-source discovery failed: {e}")
        added = [s["id"] for s in db.q("SELECT id FROM sources WHERE company_id=? AND recommended=1", [company_id])
                 if s["id"] not in before]
    by_id = {s["id"]: s for s in srcs}
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["issue"]] = counts.get(f["issue"], 0) + 1
    c = profile.get_company(company_id)
    lines = [f"# Signal Stack Health Report — {c['name']}", f"_Generated {db.now_iso()[:16].replace('T', ' ')} UTC_", "",
             f"- Sources audited: {len(srcs)}",
             f"- Healthy: {len(srcs) - len({f['source_id'] for f in findings})}",
             *(f"- {k.replace('_', ' ').title()}: {v}" for k, v in sorted(counts.items())),
             f"- New sources recommended: {len(added)}", "", "## Findings"]
    if not findings:
        lines.append("_No issues found._")
    for f in findings:
        s = by_id.get(f["source_id"], {})
        lines.append(f"- **{s.get('name')}** ({s.get('category')}) — {f['issue'].replace('_', ' ')}: {f['detail']} → "
                     f"recommend **{f['action']}**")
    lines += ["", "## Recommended additions"]
    for sid in added:
        s = db.q1("SELECT * FROM sources WHERE id=?", [sid])
        lines.append(f"- **{s['name']}** ({s['category']}, score {s['score']}) — {s['reason']}")
    if not added:
        lines.append("_None this month._")
    aid = db.insert("audits", {"company_id": company_id, "run_id": run.id, "kind": "monthly",
                               "summary": f"{len(findings)} finding(s), {len(added)} new source(s) recommended",
                               "report_json": db.jdump({"findings": findings, "added": added}),
                               "markdown": "\n".join(lines), "created_at": db.now_iso()})
    run.log(f"Audit #{aid}: {len(findings)} findings, {len(added)} new sources recommended")
    return aid


def apply_audit(audit_id: int) -> dict:
    a = db.q1("SELECT * FROM audits WHERE id=?", [audit_id])
    rep = db.jload(a["report_json"], {})
    removed = approved = 0
    for f in rep.get("findings", []):
        if f.get("action") == "remove":
            db.update("sources", f["source_id"], {"status": "removed", "status_reason": f"{a['kind']} audit: {f['detail']}",
                                                  "updated_at": db.now_iso()})
            removed += 1
    for sid in rep.get("added", []):
        db.update("sources", sid, {"status": "approved", "updated_at": db.now_iso()})
        approved += 1
    for cid in rep.get("competitors_added", []):
        db.update("competitors", cid, {"status": "approved"})
    for cid in rep.get("competitors_removed", []):
        db.update("competitors", cid, {"status": "removed"})
        db.ex("UPDATE sources SET status='removed', status_reason='competitor removed after context change' "
              "WHERE competitor_id=?", [cid])
    if a["kind"] == "reassess":
        db.update("companies", a["company_id"], {"profile_snapshot_json": db.jdump(profile.snapshot(a["company_id"]))})
    db.update("audits", audit_id, {"applied": 1})
    return {"removed": removed, "approved": approved}


# ---------------------------------------------------------------- context change
class SourceDecision(BaseModel):
    id: str
    decision: Literal["keep", "remove"]
    reason: str


class Reassessment(BaseModel):
    change_summary: str = Field(description="what changed in the business context, in 2-3 sentences")
    sources: list[SourceDecision]
    competitors: list[SourceDecision]
    new_focus: list[str] = Field(description="new areas the stack must now cover")


def _diff_snapshots(before: dict, after: dict) -> list[str]:
    out = []
    bf, af = before.get("facts", {}), after.get("facts", {})
    for field in sorted(set(bf) | set(af)):
        b, a = set(bf.get(field, [])), set(af.get(field, []))
        for v in sorted(a - b):
            out.append(f"+ {field}: {v}")
        for v in sorted(b - a):
            out.append(f"- {field}: {v}")
    ba = {x["question"]: x.get("answer") for x in before.get("answers", [])}
    for x in after.get("answers", []):
        if x["question"] in ba and ba[x["question"]] != x.get("answer"):
            out.append(f"~ answer changed — Q: {x['question']}\n    before: {ba[x['question']]}\n    after: {x.get('answer')}")
    return out


def reassess(company_id: int, run: Run) -> int:
    c = profile.get_company(company_id)
    before = db.jload(c["profile_snapshot_json"], {}) or {}
    after = profile.snapshot(company_id)
    diff = _diff_snapshots(before, after)
    if not diff:
        run.log("Business context unchanged since the Signal Stack was built")
    run.log(f"Context diff: {len(diff)} change(s)")
    srcs = db.q("SELECT * FROM sources WHERE company_id=? AND status IN ('approved','proposed') AND kind!='upload'",
                [company_id])
    comps = db.q("SELECT * FROM competitors WHERE company_id=? AND status='approved'", [company_id])
    out = llm.ask_json("reassess", f"""The business context of {c['name']} has changed. Reassess its Signal Stack.

CHANGES (+ added, - removed, ~ changed):
{chr(10).join(diff[:80]) or '(no change)'}

CURRENT PROFILE:
{profile.profile_text(company_id, 4000)}

CURRENT SOURCES:
{chr(10).join(f"[{s['id']}] {s['category']} | {s['name']} | reason: {s['reason']}" for s in srcs)}

CURRENT COMPETITORS:
{chr(10).join(f"[{x['id']}] {x['name']} — {x['description']}" for x in comps)}

For EVERY source and competitor decide keep/remove given the NEW context, with a specific reason. Remove what is no
longer useful; keep what still matters. List new_focus areas the stack must now cover.""", Reassessment,
                       use_cache=False)
    src_ids = {s["id"] for s in srcs}
    comp_ids = {x["id"] for x in comps}
    findings = []
    for d in out.sources:
        sid = int("".join(ch for ch in d.id if ch.isdigit()) or 0)
        if sid in src_ids and d.decision == "remove":
            findings.append({"source_id": sid, "issue": "no_longer_relevant", "action": "remove", "detail": d.reason})
    comp_removed = [int("".join(ch for ch in d.id if ch.isdigit()) or 0) for d in out.competitors if d.decision == "remove"]
    comp_removed = [x for x in comp_removed if x in comp_ids]
    run.log("Discovering sources for the new context")
    before_ids = {s["id"] for s in db.q("SELECT id FROM sources WHERE company_id=?", [company_id])}
    before_comps = {x["id"] for x in db.q("SELECT id FROM competitors WHERE company_id=?", [company_id])}
    discovery.discover_competitors(company_id, run, status="proposed")
    discovery.evaluate_and_store(company_id, discovery.customer_candidates(company_id, run) +
                                 discovery.market_candidates(company_id, run), run, origin="reassess")
    new_sources = db.q("SELECT * FROM sources WHERE company_id=? AND recommended=1", [company_id])
    added = [s["id"] for s in new_sources if s["id"] not in before_ids]
    new_comps = db.q("SELECT * FROM competitors WHERE company_id=?", [company_id])
    comp_added = [x for x in new_comps if x["id"] not in before_comps]
    db.ex(f"UPDATE sources SET status='proposed' WHERE id IN ({','.join('?' * len(added)) or 'NULL'}) AND status='approved'",
          added)
    by_id = {s["id"]: s for s in srcs}
    keep_reasons = {int("".join(ch for ch in d.id if ch.isdigit()) or 0): d.reason for d in out.sources if d.decision == "keep"}
    lines = [f"# What changed — Signal Stack reassessment for {c['name']}", f"_Generated {db.now_iso()[:16].replace('T', ' ')} UTC_",
             "", "## Change in business context", out.change_summary, "", "```", *(diff[:40] or ["(no change)"]), "```", "",
             f"## New focus areas", *(f"- {x}" for x in out.new_focus), "", "## Sources no longer useful (recommend removal)"]
    lines += [f"- **{by_id[f['source_id']]['name']}** — {f['detail']}" for f in findings] or ["_None._"]
    lines += ["", "## Competitors no longer relevant"]
    cmap = {x["id"]: x for x in comps}
    lines += [f"- **{cmap[i]['name']}** — " + next(d.reason for d in out.competitors
                                                    if int("".join(ch for ch in d.id if ch.isdigit()) or 0) == i)
              for i in comp_removed] or ["_None._"]
    lines += ["", "## New competitors identified"]
    lines += [f"- **{x['name']}** — {x['reason']}" for x in comp_added] or ["_None._"]
    lines += ["", "## New sources recommended"]
    for sid in added:
        s = db.q1("SELECT * FROM sources WHERE id=?", [sid])
        lines.append(f"- **{s['name']}** ({s['category']}, score {s['score']}) — {s['reason']}")
    if not added:
        lines.append("_None._")
    lines += ["", "## Sources kept"]
    lines += [f"- {by_id[i]['name']} — {r}" for i, r in keep_reasons.items() if i in by_id][:40] or ["_None._"]
    aid = db.insert("audits", {"company_id": company_id, "run_id": run.id, "kind": "reassess",
                               "summary": f"{len(findings)} source(s) to remove, {len(comp_removed)} competitor(s) to drop, "
                                          f"{len(added)} new source(s), {len(comp_added)} new competitor(s)",
                               "report_json": db.jdump({"findings": findings, "added": added,
                                                        "competitors_removed": comp_removed,
                                                        "competitors_added": [x["id"] for x in comp_added],
                                                        "diff": diff, "change_summary": out.change_summary}),
                               "markdown": "\n".join(lines), "created_at": db.now_iso()})
    run.log(f"Reassessment #{aid} ready for review")
    return aid
