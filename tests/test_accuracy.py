"""Tests for the accuracy/robustness hardening: lenient model output, crash recovery, JS-rendered sites and
sitemaps, publisher credibility, Stack Exchange, generic-advice guard, relevance trend, cross-site POSTs."""
import json
import os
from datetime import datetime, timedelta, timezone

from signalstack import audit, brief, db, fetch, interview, llm, pipeline, profile, ranking, scheduler


def _company(name="Acme", url="https://acme.example"):
    cid = profile.create_company(name, url)
    scheduler.ensure_schedules(cid)
    pipeline.start("research", cid, background=False)
    while (q := interview.next_question(cid)):
        interview.answer(cid, q["id"], "We compete with RivalOne and want Canada growth")
    return cid


def test_model_output_is_coerced_not_rejected():
    from signalstack.analysis import Analyses
    from signalstack.brief import Synthesis
    raw = {"analyses": [{"id": 7, "significant": "yes", "headline": "H", "what_happened": "W", "evidence_quotes": "q",
                         "is_primary_source": "false", "business_area": ["pricing", "product"], "signal_type": "Threat",
                         "relevance": 4.6, "impact": "high", "urgency": 9, "why_it_matters": "x", "suggested_action": "y"},
                        {"id": "R8", "garbage": True}]}
    a = Analyses.model_validate(llm.coerce(Analyses, raw)).analyses
    assert len(a) == 1, "a malformed item is dropped, not the whole batch"
    a = a[0]
    assert (a.id, a.signal_type, a.relevance, a.impact, a.urgency, a.evidence_quotes) == ("7", "threat", 5, 4, 5, ["q"])
    assert a.significant is True and a.is_primary_source is False and a.business_area == "pricing; product"
    s = Synthesis.model_validate(llm.coerce(Synthesis, {"executive_summary": [{"headline": "h", "detail": "d", "Signal_IDs": "S1"}],
                                                         "opportunities": [], "risks": None, "actions": [], "watch": []}))
    assert s.executive_summary[0].signal_ids == ["S1"] and s.risks == []


def test_interrupted_runs_are_recovered(env):
    cid = profile.create_company("Acme", "https://acme.example")
    dead = db.insert("runs", {"company_id": cid, "kind": "weekly", "trigger": "scheduled", "status": "running",
                              "pid": 999999, "created_at": db.now_iso()})
    mine = db.insert("runs", {"company_id": cid, "kind": "monitor", "trigger": "manual", "status": "running",
                              "pid": os.getpid(), "created_at": db.now_iso()})
    alive_other = db.insert("runs", {"company_id": cid, "kind": "brief", "trigger": "manual", "status": "running",
                                     "pid": 1, "created_at": db.now_iso()})
    assert db.recover_interrupted_runs() == 2
    st = {r["id"]: r["status"] for r in db.q("SELECT id, status FROM runs")}
    assert st[dead] == "failed" and st[mine] == "failed" and st[alive_other] == "running"


def test_js_rendered_site_and_sitemap(env):
    rendered = {"https://spa.example/": "<html><head><title>Spa Analytics</title><meta name='description' content='Spa "
                "helps clinics book patients online.'></head><body><main><p>" + "Spa helps independent clinics manage "
                "online bookings, reminders and payments. " * 12 + "</p></main></body></html>",
                "https://spa.example/about-us": "<html><body><main><p>" + "Founded in 2019 in Pune, Spa serves 400 clinics. " * 10 +
                "</p></main></body></html>"}
    fetch.set_render_override(lambda u: rendered.get(u, "<html><body>thin</body></html>"))
    try:
        cid = profile.create_company("Spa", "https://spa.example")
        run, res = pipeline.start("research", cid, background=False)
    finally:
        fetch.set_render_override(None)
    log = db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    assert "rendered client-side" in log and "sitemap" in log
    docs = db.q("SELECT url, text FROM research_docs WHERE company_id=? AND kind='site'", [cid])
    urls = {d["url"] for d in docs}
    assert "https://spa.example/about-us" in urls and "https://spa.example/pricing" in urls
    assert "https://spa.example/blog/2026/a/b/post" not in urls, "section pages are preferred over deep posts"
    assert any("400 clinics" in d["text"] for d in docs)


def test_render_never_used_to_get_past_a_block(env):
    calls = []
    fetch.set_render_override(lambda u: calls.append(u) or "<html><body>x</body></html>")
    try:
        from signalstack import extract
        r, page, rendered = extract.load_page("https://rival-two.example/")   # robots.txt disallows everything
    finally:
        fetch.set_render_override(None)
    assert r.blocked and page is None and not rendered and not calls


def test_publisher_domain_credibility_and_stackexchange(env):
    cid = _company()
    pipeline.start("discovery", cid, True, background=False)
    se = db.q("SELECT * FROM sources WHERE company_id=? AND kind='stackexchange'", [cid])
    assert se and se[0]["status"] == "approved" and se[0]["category"] == "customers"
    pipeline.start("weekly", cid, background=False)
    recs = db.q("SELECT * FROM records WHERE company_id=?", [cid])
    assert any(r["url"].startswith("https://travel.stackexchange.com/") for r in recs)
    gov = [r for r in recs if r["publisher_domain"] == "gov.uk"]
    assert gov, "the original publisher's domain is kept for aggregated news items"
    sig = db.q1("SELECT * FROM signals WHERE record_id=?", [gov[0]["id"]])
    if sig:
        assert sig["source_credibility"] == 5.0
    assert ranking.source_credibility({"kind": "news", "credible_score": 4}, {"publisher_domain": "gov.uk", "url": "x"}) == 5.0
    toi = next(r for r in recs if r["publisher_domain"] == "timesofindia.example")
    assert ranking.source_credibility({"kind": "news", "credible_score": 4}, toi) == 3.5


def test_generic_recommendations_are_rewritten_or_removed(env):
    cid = _company()
    pipeline.start("discovery", cid, True, background=False)
    pipeline.start("weekly", cid, background=False)
    b = db.q1("SELECT * FROM briefs WHERE company_id=?", [cid])
    assert "Monitor the market closely" not in b["markdown"]
    assert "Prepare a response to:" in b["markdown"]
    v = json.loads(b["validation_json"])
    assert v["rewritten"] >= 1
    assert "Specificity check" in b["markdown"]
    assert brief.is_generic("Leverage social media to build brand awareness", [], ["Acme"])
    sig = {"headline": "Graduate Route review announced", "what_happened": "Home Office review of the Graduate Route"}
    assert not brief.is_generic("Brief counsellors on the Graduate Route review", [sig], ["Acme"])
    assert not brief.is_generic("Match RivalOne's free IELTS offer", [], ["Acme", "RivalOne"])


def test_declining_relevance_trend(env):
    cid = profile.create_company("Acme", "https://acme.example")
    now = datetime.now(timezone.utc)
    sid = db.insert("sources", {"company_id": cid, "category": "market", "name": "S", "url": "https://x.example/feed",
                                "kind": "rss", "status": "approved", "created_at": db.now_iso(), "updated_at": db.now_iso()})
    for i in range(12):
        old = i < 6
        when = (now - timedelta(days=60 if old else 5, hours=i)).isoformat()
        db.insert("records", {"company_id": cid, "source_id": sid, "category": "market", "url": f"https://x.example/{i}",
                              "discovered_at": when, "content_hash": f"h{i}",
                              "triage_json": json.dumps({"relevance": 4 if old else (4 if i == 6 else 1)})})
    t = audit.relevance_trend(sid)
    assert t["prior"] == 1.0 and t["prior_n"] == 6 and t["recent_n"] == 6 and round(t["recent"], 2) == 0.17


def test_cross_site_post_refused(env):
    from signalstack import create_app
    client = create_app(start_scheduler=False).test_client()
    r = client.post("/companies", data={"name": "X", "url": "https://x.example"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/companies", data={"name": "", "url": ""}, headers={"Origin": "http://localhost"})
    assert r.status_code == 302


def test_doctor_runs_without_crashing(env, capsys):
    from signalstack.__main__ import cmd_doctor
    code = cmd_doctor(None)
    out = capsys.readouterr().out
    assert "LLM providers" in out and "Stack Exchange API" in out and code in (0, 1)
    assert "Reddit" not in out


def test_weekly_refuses_empty_brief_without_approved_sources(env):
    cid = _company()
    pipeline.start("discovery", cid, False, background=False)       # sources proposed, none approved
    run, res = pipeline.start("weekly", cid, background=False)
    assert res["status"] == "failed" and "Approve all recommended" in res["error"]
    assert db.q1("SELECT COUNT(*) n FROM briefs WHERE company_id=?", [cid])["n"] == 0


def test_rate_limited_fetch_is_retried_once(env, monkeypatch):
    monkeypatch.setattr(fetch, "_RETRY_WAIT", 0)
    replies = iter([(429, "https://api.gdeltproject.org/x", "text/plain", "slow down"),
                    (200, "https://api.gdeltproject.org/x", "application/rss+xml", "<rss></rss>")])
    fetch.set_transport(lambda url, h, t: next(replies))
    r = fetch.fetch("https://api.gdeltproject.org/x", kind="api")
    assert r.ok and r.status == 200
