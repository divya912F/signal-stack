"""Dashboard (Flask, server-rendered)."""
from __future__ import annotations

import io
import threading
from datetime import datetime, timedelta, timezone
from functools import wraps

import markdown as md
from flask import (Blueprint, Response, abort, flash, jsonify, redirect, render_template, request,
                   send_file, url_for)
from markupsafe import Markup

from . import audit, brief, db, discovery, interview, internal, llm, pipeline, profile, runs, scheduler, search
from .config import settings

bp = Blueprint("ui", __name__)


# ---------------------------------------------------------------- helpers
def company_or_404(cid: int) -> dict:
    c = profile.get_company(cid)
    if not c:
        abort(404)
    return c


def safe_markdown(text: str) -> Markup:
    # Source text is untrusted: neutralise raw HTML before Markdown conversion.
    # Escaping "<" is enough to prevent any tag from opening; ">" is kept for Markdown blockquotes.
    escaped = (text or "").replace("&", "&amp;").replace("<", "&lt;")
    out = md.markdown(escaped, extensions=["tables", "sane_lists", "fenced_code"])
    # Links come from crawled sources: only allow http(s) and internal anchors.
    import re as _re
    out = _re.sub(r'href="(?!https?://|#|/)[^"]*"', 'href="#"', out)
    return Markup(out)


def start_job(kind: str, cid: int, *args, msg: str):
    try:
        run, _ = pipeline.start(kind, cid, *args)
        flash(f"{msg} (run #{run.id})", "info")
    except Exception as e:
        flash(str(e), "error")


@bp.app_template_filter("ago")
def ago(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return ts
    s = (datetime.now(timezone.utc) - dt).total_seconds()
    future = s < 0
    s = abs(s)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            v = f"{int(s // n)}{unit}"
            return f"in {v}" if future else f"{v} ago"
    return "now" if not future else "in <1m"


@bp.app_template_filter("local")
def local_time(ts: str | None, tz: str = "UTC") -> str:
    if not ts:
        return "—"
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromisoformat(ts).astimezone(ZoneInfo(tz)).strftime("%a %d %b %Y, %H:%M")
    except Exception:
        return ts


@bp.app_template_filter("duration")
def duration(r: dict) -> str:
    try:
        s = (datetime.fromisoformat(r["finished_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds()
    except (TypeError, ValueError, KeyError):
        return ""
    return f"{int(s // 60)}m {int(s % 60)}s" if s >= 60 else f"{int(s)}s"


@bp.app_template_filter("jl")
def jl(s):
    return db.jload(s, [])


@bp.app_template_filter("md")
def md_filter(s):
    return safe_markdown(s)


@bp.app_context_processor
def inject():
    failed = db.q("SELECT r.*, c.name AS company FROM runs r LEFT JOIN companies c ON c.id=r.company_id "
                  "WHERE r.status='failed' AND r.acknowledged=0 ORDER BY r.id DESC LIMIT 5")
    from . import __version__
    return {"app_version": __version__, "failed_runs": failed, "PROFILE_FIELDS": profile.PROFILE_FIELDS, "now_iso": db.now_iso(),
            "llm_providers": llm.available_providers(), "search_providers": search.web_search_providers(),
            "reddit_enabled": search.reddit_enabled(), "sched_heartbeat": scheduler.heartbeat()}


def company_counts(cid: int) -> dict:
    one = lambda sql: db.q1(sql, [cid])["n"]  # noqa: E731
    return {
        "approved": one("SELECT COUNT(*) n FROM sources WHERE company_id=? AND status='approved'"),
        "approved_external": one("SELECT COUNT(*) n FROM sources WHERE company_id=? AND status='approved' AND kind!='upload'"),
        "proposed": one("SELECT COUNT(*) n FROM sources WHERE company_id=? AND status='proposed'"),
        "competitors": one("SELECT COUNT(*) n FROM competitors WHERE company_id=? AND status='approved'"),
        "records": one("SELECT COUNT(*) n FROM records WHERE company_id=?"),
        "signals": one("SELECT COUNT(*) n FROM signals WHERE company_id=?"),
        "briefs": one("SELECT COUNT(*) n FROM briefs WHERE company_id=?"),
    }


# ---------------------------------------------------------------- basic auth (optional, for deployments)
def init_csrf(app):
    """Reject cross-site form posts: a POST whose Origin/Referer names another host is refused.
    (Non-browser clients without these headers, and the secret-protected /cron/ endpoint, are unaffected.)"""
    from urllib.parse import urlparse

    @app.before_request
    def _same_origin():
        if request.method != "POST" or request.path.startswith("/cron/"):
            return None
        src = request.headers.get("Origin") or request.headers.get("Referer")
        if src and urlparse(src).netloc and urlparse(src).netloc != request.host:
            return Response("Cross-site request refused", 403)
        return None


def init_auth(app):
    import os
    user, pw = os.getenv("BASIC_AUTH_USER"), os.getenv("BASIC_AUTH_PASSWORD")
    if not (user and pw):
        return

    @app.before_request
    def _auth():
        if request.path.startswith(("/cron/", "/health", "/static/")):
            return None
        a = request.authorization
        if not a or a.username != user or a.password != pw:
            return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Signal Stack"'})
        return None


# ---------------------------------------------------------------- home
@bp.get("/")
def index():
    companies = db.q("SELECT * FROM companies ORDER BY id DESC")
    for c in companies:
        c["counts"] = company_counts(c["id"])
        c["active"] = runs.active(c["id"])
    return render_template("index.html", companies=companies)


@bp.post("/companies")
def create_company():
    name, url = request.form.get("name", "").strip(), request.form.get("url", "").strip()
    if not name or not url:
        flash("Company name and website are required", "error")
        return redirect(url_for("ui.index"))
    cid = profile.create_company(name, url)
    scheduler.ensure_schedules(cid)
    start_job("research", cid, msg=f"Researching {name}")
    return redirect(url_for("ui.overview", cid=cid))


@bp.post("/c/<int:cid>/delete")
def delete_company(cid):
    db.ex("DELETE FROM companies WHERE id=?", [cid])
    flash("Company deleted", "info")
    return redirect(url_for("ui.index"))


# ---------------------------------------------------------------- overview
@bp.get("/c/<int:cid>")
def overview(cid):
    c = company_or_404(cid)
    recent = db.q("SELECT * FROM runs WHERE company_id=? ORDER BY id DESC LIMIT 8", [cid])
    sched = db.q("SELECT * FROM schedules WHERE company_id=? ORDER BY kind", [cid])
    latest_brief = db.q1("SELECT id, title, created_at FROM briefs WHERE company_id=? ORDER BY id DESC LIMIT 1", [cid])
    top = db.q("SELECT * FROM signals WHERE company_id=? ORDER BY created_at DESC, score DESC LIMIT 6", [cid])
    return render_template("overview.html", c=c, counts=company_counts(cid), recent=recent, sched=sched,
                           active=runs.active(cid), latest_brief=latest_brief, top=top,
                           iv=interview.status(cid))


@bp.post("/c/<int:cid>/run/<kind>")
def run_kind(cid, kind):
    company_or_404(cid)
    labels = {"research": "Re-running research", "monitor": "Crawling and analysing sources",
              "weekly": "Running the full weekly pipeline (crawl → analyse → brief)", "brief": "Generating brief from stored signals",
              "monthly_audit": "Running the Signal Stack audit", "reassess": "Reassessing the Signal Stack for the new context"}
    if kind == "discovery":
        start_job("discovery", cid, request.form.get("auto_approve") == "1", msg="Building the Signal Stack")
    elif kind in labels:
        start_job(kind, cid, msg=labels[kind])
    else:
        abort(404)
    return redirect(request.referrer or url_for("ui.overview", cid=cid))


# ---------------------------------------------------------------- profile
@bp.get("/c/<int:cid>/profile")
def profile_page(cid):
    c = company_or_404(cid)
    docs = db.q("SELECT kind, url, title FROM research_docs WHERE company_id=? ORDER BY id", [cid])
    return render_template("profile.html", c=c, grouped=profile.grouped(cid), docs=docs)


@bp.post("/c/<int:cid>/profile/fact")
def profile_fact(cid):
    company_or_404(cid)
    fid = request.form.get("fact_id")
    if request.form.get("action") == "delete" and fid:
        db.ex("DELETE FROM profile_facts WHERE id=? AND company_id=?", [fid, cid])
    elif fid:
        db.ex("UPDATE profile_facts SET value=?, status='founder', updated_at=? WHERE id=? AND company_id=?",
              [request.form.get("value", "").strip(), db.now_iso(), fid, cid])
    else:
        profile.upsert_fact(cid, request.form.get("field", "company_summary"), request.form.get("value", ""), "founder",
                            None, "edited in dashboard")
    flash("Profile updated. Use “Reassess Signal Stack” if the business context changed.", "info")
    return redirect(url_for("ui.profile_page", cid=cid) + "#" + request.form.get("field", ""))


# ---------------------------------------------------------------- interview
@bp.get("/c/<int:cid>/interview")
def interview_page(cid):
    c = company_or_404(cid)
    current, err = None, None
    if c["stage"] != "created":
        try:
            current = interview.next_question(cid)
        except Exception as e:
            err = str(e)
    return render_template("interview.html", c=c, history=interview.history(cid), current=current,
                           st=interview.status(cid), err=err, topics=interview.TOPICS,
                           core=interview.CORE_QUESTIONS)


@bp.post("/c/<int:cid>/interview/answer")
def interview_answer(cid):
    company_or_404(cid)
    try:
        interview.answer(cid, int(request.form["qa_id"]), request.form.get("answer"),
                         skip=request.form.get("action") == "skip")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("ui.interview_page", cid=cid) + "#current")


@bp.post("/c/<int:cid>/interview/edit/<int:qa_id>")
def interview_edit(cid, qa_id):
    company_or_404(cid)
    try:
        interview.edit_answer(cid, qa_id, request.form.get("answer", ""))
        flash("Answer updated and profile refreshed. Reassess the Signal Stack if this changes the business context.", "info")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("ui.interview_page", cid=cid))


@bp.post("/c/<int:cid>/interview/reset")
def interview_reset(cid):
    interview.reset(cid)
    flash("Interview reset", "info")
    return redirect(url_for("ui.interview_page", cid=cid))


# ---------------------------------------------------------------- signal stack & sources
@bp.get("/c/<int:cid>/stack")
def stack(cid):
    c = company_or_404(cid)
    srcs = db.q("SELECT s.*, k.name AS competitor FROM sources s LEFT JOIN competitors k ON k.id=s.competitor_id "
                "WHERE s.company_id=? AND s.status='approved' ORDER BY s.category, s.score DESC", [cid])
    comps = db.q("SELECT * FROM competitors WHERE company_id=? AND status='approved' ORDER BY overlap DESC", [cid])
    for k in comps:
        k["sources"] = [s for s in srcs if s["competitor_id"] == k["id"]]
        k["signals"] = db.q("SELECT id, headline, created_at, signal_type FROM signals WHERE competitor_id=? "
                            "ORDER BY id DESC LIMIT 4", [k["id"]])
    by_cat = {cat: [s for s in srcs if s["category"] == cat] for cat in discovery.CATEGORIES}
    return render_template("stack.html", c=c, by_cat=by_cat, comps=comps, counts=company_counts(cid),
                           active=runs.active(cid))


@bp.get("/c/<int:cid>/sources")
def sources(cid):
    c = company_or_404(cid)
    status = request.args.get("status", "all")
    sql = ("SELECT s.*, k.name AS competitor FROM sources s LEFT JOIN competitors k ON k.id=s.competitor_id "
           "WHERE s.company_id=?")
    params: list = [cid]
    if status != "all":
        sql += " AND s.status=?"
        params.append(status)
    srcs = db.q(sql + " ORDER BY CASE s.status WHEN 'proposed' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, s.recommended DESC, "
                      "s.category, s.score DESC", params)
    seen: dict[str, int] = {}
    from .fetch import normalize_url
    for s in srcs:
        key = normalize_url(s["url"]) + "|" + (s["query"] or "")
        s["duplicate_of"] = seen.get(key)
        seen.setdefault(key, s["id"])
    comps = db.q("SELECT * FROM competitors WHERE company_id=? ORDER BY status, overlap DESC", [cid])
    audits = db.q("SELECT * FROM audits WHERE company_id=? ORDER BY id DESC LIMIT 5", [cid])
    return render_template("sources.html", c=c, srcs=srcs, status=status, comps=comps, audits=audits,
                           counts=company_counts(cid), active=runs.active(cid))


@bp.get("/c/<int:cid>/sources/<int:sid>")
def source_detail(cid, sid):
    c = company_or_404(cid)
    s = db.q1("SELECT * FROM sources WHERE id=? AND company_id=?", [sid, cid]) or abort(404)
    checks = db.q("SELECT * FROM source_checks WHERE source_id=? ORDER BY id DESC LIMIT 50", [sid])
    recs = db.q("SELECT * FROM records WHERE source_id=? ORDER BY discovered_at DESC LIMIT 100", [sid])
    return render_template("source_detail.html", c=c, s=s, checks=checks, recs=recs, probe=db.jload(s["probe_json"], {}))


@bp.post("/c/<int:cid>/sources/<int:sid>/status")
def source_status(cid, sid):
    new = request.form.get("status")
    if new not in ("approved", "removed", "rejected", "proposed"):
        abort(400)
    db.ex("UPDATE sources SET status=?, status_reason=?, updated_at=? WHERE id=? AND company_id=?",
          [new, request.form.get("reason") or f"{new} by founder", db.now_iso(), sid, cid])
    return redirect(request.referrer or url_for("ui.sources", cid=cid))


@bp.post("/c/<int:cid>/sources/approve-recommended")
def approve_recommended(cid):
    n = db.q1("SELECT COUNT(*) n FROM sources WHERE company_id=? AND status='proposed' AND recommended=1", [cid])["n"]
    db.ex("UPDATE sources SET status='approved', updated_at=? WHERE company_id=? AND status='proposed' AND recommended=1",
          [db.now_iso(), cid])
    flash(f"Approved {n} recommended sources", "info")
    return redirect(url_for("ui.sources", cid=cid))


@bp.post("/c/<int:cid>/sources/add")
def add_source(cid):
    company_or_404(cid)
    url, cat = request.form.get("url", "").strip(), request.form.get("category", "market")
    name, reason = request.form.get("name"), request.form.get("reason")
    if not url.startswith("http"):
        flash("Enter a full URL (https://…)", "error")
        return redirect(url_for("ui.sources", cid=cid))
    run = runs.create(cid, "discovery", "manual")

    def job(r):
        sid = discovery.add_manual_source(cid, url, cat, name, reason, r)
        return {"source_id": sid}
    runs.start_background(run, job)
    flash(f"Checking and evaluating {url} (run #{run.id}); it will appear below when done", "info")
    return redirect(url_for("ui.sources", cid=cid))


@bp.post("/c/<int:cid>/competitors/<int:kid>/status")
def competitor_status(cid, kid):
    new = request.form.get("status", "removed")
    db.ex("UPDATE competitors SET status=? WHERE id=? AND company_id=?", [new, kid, cid])
    if new == "removed":
        db.ex("UPDATE sources SET status='removed', status_reason='competitor removed' WHERE competitor_id=? AND company_id=?",
              [kid, cid])
    return redirect(request.referrer or url_for("ui.sources", cid=cid))


@bp.post("/c/<int:cid>/competitors/add")
def competitor_add(cid):
    company_or_404(cid)
    name, url = request.form.get("name", "").strip(), request.form.get("url", "").strip()
    if not (name and url.startswith("http")):
        flash("Competitor name and full URL required", "error")
        return redirect(url_for("ui.sources", cid=cid))
    from .fetch import domain_of
    kid = db.insert("competitors", {"company_id": cid, "name": name, "url": url, "domain": domain_of(url), "kind": "direct",
                                    "description": request.form.get("description", ""),
                                    "reason": request.form.get("reason") or "Added by the founder", "overlap": 4,
                                    "origin": "manual", "status": "approved", "created_at": db.now_iso()})
    run = runs.create(cid, "discovery", "manual")

    def job(r):
        from . import extract, fetch
        res = fetch.fetch(url)
        f = {"name": name, "url": url, "domain": domain_of(url), "competitor_id": kid,
             "page": extract.parse_html(res.text, res.final_url or url) if res.ok else None}
        discovery._competitor_sources(cid, [f], r, origin="manual")
        return {"competitor_id": kid}
    runs.start_background(run, job)
    flash(f"Added {name}; discovering its sources (run #{run.id})", "info")
    return redirect(url_for("ui.sources", cid=cid))


# ---------------------------------------------------------------- feed & records
@bp.get("/c/<int:cid>/feed")
def feed(cid):
    c = company_or_404(cid)
    a = request.args
    sql = ("SELECT g.*, r.url, r.publisher, r.published_at, r.title AS record_title FROM signals g "
           "LEFT JOIN records r ON r.id=g.record_id WHERE g.company_id=?")
    p: list = [cid]
    if a.get("category"):
        sql += " AND g.category=?"; p.append(a["category"])
    if a.get("competitor"):
        sql += " AND g.competitor_id=?"; p.append(a["competitor"])
    if a.get("type"):
        sql += " AND g.signal_type=?"; p.append(a["type"])
    if a.get("min_relevance"):
        sql += " AND g.relevance>=?"; p.append(float(a["min_relevance"]))
    if a.get("min_impact"):
        sql += " AND g.impact>=?"; p.append(float(a["min_impact"]))
    if a.get("verification"):
        sql += " AND g.verification LIKE ?"; p.append(a["verification"] + "%")
    if a.get("since"):
        sql += " AND COALESCE(r.published_at, g.created_at)>=?"; p.append(a["since"])
    if a.get("until"):
        sql += " AND COALESCE(r.published_at, g.created_at)<=?"; p.append(a["until"] + "T23:59:59")
    order = "g.score DESC" if a.get("sort") == "score" else "COALESCE(r.published_at, g.created_at) DESC"
    sigs = db.q(sql + f" ORDER BY {order} LIMIT 300", p)
    comps = db.q("SELECT id, name FROM competitors WHERE company_id=? ORDER BY name", [cid])
    return render_template("feed.html", c=c, sigs=sigs, comps=comps, a=a)


@bp.get("/c/<int:cid>/records")
def records(cid):
    c = company_or_404(cid)
    cat = request.args.get("category")
    sql = "SELECT r.*, s.name AS source_name FROM records r LEFT JOIN sources s ON s.id=r.source_id WHERE r.company_id=?"
    p: list = [cid]
    if cat:
        sql += " AND r.category=?"; p.append(cat)
    recs = db.q(sql + " ORDER BY r.discovered_at DESC LIMIT 500", p)
    for r in recs:
        r["triage"] = db.jload(r["triage_json"], {}) or {}
    return render_template("records.html", c=c, recs=recs, cat=cat)


# ---------------------------------------------------------------- briefs
@bp.get("/c/<int:cid>/briefs")
def briefs(cid):
    c = company_or_404(cid)
    rows = db.q("SELECT id, title, created_at, period_start, period_end, status, validation_json FROM briefs "
                "WHERE company_id=? ORDER BY id DESC", [cid])
    return render_template("briefs.html", c=c, rows=rows, active=runs.active(cid))


@bp.get("/c/<int:cid>/briefs/<int:bid>")
def brief_view(cid, bid):
    c = company_or_404(cid)
    b = db.q1("SELECT * FROM briefs WHERE id=? AND company_id=?", [bid, cid]) or abort(404)
    acts = db.q("SELECT * FROM actions WHERE brief_id=? ORDER BY priority", [bid])
    return render_template("brief.html", c=c, b=b, acts=acts, body=safe_markdown(b["markdown"]))


@bp.get("/c/<int:cid>/briefs/<int:bid>/export.<fmt>")
def brief_export(cid, bid, fmt):
    b = db.q1("SELECT * FROM briefs WHERE id=? AND company_id=?", [bid, cid]) or abort(404)
    name = f"monday-brief-{cid}-{b['created_at'][:10]}"
    if fmt == "md":
        return send_file(io.BytesIO(b["markdown"].encode()), mimetype="text/markdown", as_attachment=True,
                         download_name=name + ".md")
    if fmt == "html":
        return send_file(io.BytesIO(brief.to_html(b["markdown"], b["title"]).encode()), mimetype="text/html",
                         as_attachment=True, download_name=name + ".html")
    abort(404)


@bp.post("/c/<int:cid>/briefs/<int:bid>/deliver")
def brief_deliver(cid, bid):
    try:
        flash(brief.deliver(bid), "info")
    except Exception as e:
        flash(f"Delivery failed: {e}", "error")
    return redirect(url_for("ui.brief_view", cid=cid, bid=bid))


@bp.post("/actions/<int:aid>/status")
def action_status(aid):
    db.ex("UPDATE actions SET status=?, updated_at=? WHERE id=?", [request.form.get("status", "open"), db.now_iso(), aid])
    return redirect(request.referrer or url_for("ui.index"))


# ---------------------------------------------------------------- internal uploads
@bp.get("/c/<int:cid>/internal")
def internal_page(cid):
    c = company_or_404(cid)
    ups = db.q("SELECT * FROM uploads WHERE company_id=? ORDER BY id DESC", [cid])
    sigs = db.q("SELECT * FROM signals WHERE company_id=? AND category='internal' ORDER BY score DESC LIMIT 50", [cid])
    return render_template("internal.html", c=c, ups=ups, sigs=sigs, allowed=", ".join(sorted(internal.ALLOWED)))


@bp.post("/c/<int:cid>/internal/upload")
def internal_upload(cid):
    company_or_404(cid)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose a file", "error")
        return redirect(url_for("ui.internal_page", cid=cid))
    try:
        uid = internal.save_upload(cid, f.filename, f.read(), request.form.get("label", ""),
                                   is_sample=request.form.get("is_sample") == "1")
        run, _ = pipeline.start("ingest", cid, uid)
        flash(f"Uploaded {f.filename}; extracting insights (run #{run.id})", "info")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("ui.internal_page", cid=cid))


# ---------------------------------------------------------------- audits
@bp.get("/c/<int:cid>/audits")
def audits(cid):
    c = company_or_404(cid)
    rows = db.q("SELECT * FROM audits WHERE company_id=? ORDER BY id DESC", [cid])
    return render_template("audits.html", c=c, rows=rows, active=runs.active(cid))


@bp.get("/c/<int:cid>/audits/<int:aid>")
def audit_view(cid, aid):
    c = company_or_404(cid)
    a = db.q1("SELECT * FROM audits WHERE id=? AND company_id=?", [aid, cid]) or abort(404)
    return render_template("audit.html", c=c, a=a, body=safe_markdown(a["markdown"]))


@bp.post("/c/<int:cid>/audits/<int:aid>/apply")
def audit_apply(cid, aid):
    res = audit.apply_audit(aid)
    flash(f"Applied: {res['removed']} source(s) removed, {res['approved']} new source(s) approved", "info")
    return redirect(url_for("ui.audit_view", cid=cid, aid=aid))


# ---------------------------------------------------------------- settings & schedules
@bp.get("/c/<int:cid>/settings")
def settings_page(cid):
    c = company_or_404(cid)
    scheduler.ensure_schedules(cid)
    sched = db.q("SELECT * FROM schedules WHERE company_id=? ORDER BY kind", [cid])
    usage = db.q("SELECT * FROM llm_usage ORDER BY day DESC, provider LIMIT 20")
    return render_template("settings.html", c=c, sched=sched, usage=usage, smtp=bool(settings.smtp_host))


@bp.post("/c/<int:cid>/settings")
def settings_save(cid):
    company_or_404(cid)
    f = request.form
    vals = {k: f.get(k, "").strip() for k in ("briefing_day", "briefing_time", "timezone", "audit_time", "news_country",
                                             "email_to")}
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(vals["timezone"])
    except Exception:
        flash(f"Unknown time zone {vals['timezone']!r}", "error")
        return redirect(url_for("ui.settings_page", cid=cid))
    for k in ("monitor_every_hours", "audit_day", "lookback_days"):
        try:
            vals[k] = int(f.get(k, 0))
        except ValueError:
            pass
    profile.update_settings(cid, vals)
    scheduler.ensure_schedules(cid, reset=True)
    flash("Settings saved; schedules recalculated", "info")
    return redirect(url_for("ui.settings_page", cid=cid))


@bp.post("/c/<int:cid>/schedules/<kind>/<action>")
def schedule_action(cid, kind, action):
    sch = db.q1("SELECT * FROM schedules WHERE company_id=? AND kind=?", [cid, kind]) or abort(404)
    if action == "toggle":
        db.update("schedules", sch["id"], {"enabled": 0 if sch["enabled"] else 1})
    elif action == "soon":  # demo helper: make the schedule due in 2 minutes
        t = (datetime.now(timezone.utc) + timedelta(minutes=2)).replace(microsecond=0).isoformat()
        db.update("schedules", sch["id"], {"next_run_at": t, "enabled": 1})
        flash(f"{kind} will run automatically in ~2 minutes (scheduler tick every {settings.scheduler_tick_seconds}s)", "info")
    return redirect(url_for("ui.settings_page", cid=cid))


# ---------------------------------------------------------------- runs
@bp.get("/c/<int:cid>/runs")
def runs_page(cid):
    c = company_or_404(cid)
    rows = db.q("SELECT * FROM runs WHERE company_id=? ORDER BY id DESC LIMIT 200", [cid])
    return render_template("runs.html", c=c, rows=rows)


@bp.get("/runs/<int:rid>")
def run_view(rid):
    r = db.q1("SELECT * FROM runs WHERE id=?", [rid]) or abort(404)
    c = profile.get_company(r["company_id"]) if r["company_id"] else None
    return render_template("run.html", r=r, c=c, stats=db.jload(r["stats_json"], {}))


@bp.get("/runs/<int:rid>.json")
def run_json(rid):
    r = db.q1("SELECT id, status, progress, log, kind FROM runs WHERE id=?", [rid]) or abort(404)
    r["log"] = "\n".join(r["log"].splitlines()[-40:])
    return jsonify(r)


@bp.post("/runs/<int:rid>/ack")
def run_ack(rid):
    db.update("runs", rid, {"acknowledged": 1})
    return redirect(request.referrer or url_for("ui.index"))


# ---------------------------------------------------------------- cron + health
@bp.post("/cron/tick")
def cron_tick():
    if not settings.cron_secret or request.headers.get("X-Cron-Secret") != settings.cron_secret:
        abort(403)

    def work():
        try:
            scheduler.run_due(trigger="cron")
        finally:
            db.close()
    threading.Thread(target=work, daemon=True).start()
    return jsonify({"accepted": True, "at": db.now_iso()})


@bp.get("/health")
def health():
    return jsonify({"ok": True, "llm": llm.available_providers(), "search": search.web_search_providers(),
                    "scheduler_heartbeat": scheduler.heartbeat()})
