"""End-to-end pipeline tests on a fake web + fake model (no network)."""
import json
from datetime import datetime, timedelta, timezone

from signalstack import audit, db, discovery, fetch, interview, pipeline, profile, research, runs, scheduler, search


def _setup_company(answer_all=True):
    cid = profile.create_company("Acme", "https://acme.example")
    scheduler.ensure_schedules(cid)
    run, res = pipeline.start("research", cid, background=False)
    assert res["status"] in ("success", "partial"), db.q1("SELECT * FROM runs WHERE id=?", [run.id])
    for i in range(interview.CORE_QUESTIONS):
        q = interview.next_question(cid)
        assert q is not None
        if i == 3:
            interview.answer(cid, q["id"], None, skip=True)
        else:
            interview.answer(cid, q["id"], f"Answer {i}: we compete with RivalOne and want Canada growth", skip=False)
    assert interview.next_question(cid) is None
    return cid


def test_research_marks_verified_and_downgrades_bad_quotes(env):
    cid = profile.create_company("Acme", "https://acme.example")
    run, res = pipeline.start("research", cid, background=False)
    facts = {f["field"]: f for f in profile.facts(cid)}
    assert facts["company_summary"]["status"] == "verified" and facts["company_summary"]["source_url"]
    assert facts["geographies"]["status"] == "assumed", "a quote not present in the source must be downgraded"
    assert res["downgraded"] == 1
    log = db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    assert "1 claims downgraded because the quote failed verification" in log
    # robots.txt disallows /private on acme.example → never fetched
    assert not any("/private" in h for h in env["web"].hits)
    assert profile.get_company(cid)["settings"]["app_ids"] == ["123456789"]


def test_profile_verification_requires_a_five_to_twenty_word_quote():
    source = "Acme helps Indian students get admitted to UK and Canadian universities."
    assert not research._profile_quote_supported("Acme helps students", source)
    assert research._profile_quote_supported("Acme helps Indian students get admitted", source)
    assert not research._profile_quote_supported(
        "Acme helps Indian students get admission to UK and Canadian universities", source
    )
    assert not research._profile_quote_supported(
        "Acme helps Indian students get admitted to UK and Canadian universities with free counselling services",
        source,
    )


def test_news_search_falls_back_when_preferred_provider_fails(env, monkeypatch):
    monkeypatch.setenv("NEWS_PROVIDER", "gdelt")
    monkeypatch.setattr(fetch, "_RETRY_WAIT", 0)
    transport = env["web"].transport

    def rate_limit_gdelt(url, headers, timeout):
        if url.startswith("https://api.gdeltproject.org/"):
            return 429, url, "text/plain", "rate limited"
        return transport(url, headers, timeout)

    fetch.set_transport(rate_limit_gdelt)
    cid = profile.create_company("Acme", "https://acme.example")
    run, res = pipeline.start("research", cid, background=False)
    log = db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    assert res["status"] in ("success", "partial")
    assert "News search (google):" in log
    assert any(url.startswith("https://news.google.com/rss/search") for url in env["web"].hits)


def test_empty_news_feeds_use_existing_web_search_news_results(env, monkeypatch):
    monkeypatch.setenv("NEWS_PROVIDER", "gdelt")
    transport = env["web"].transport

    def empty_news_feeds(url, headers, timeout):
        if url.startswith("https://api.gdeltproject.org/") or url.startswith("https://www.bing.com/news/"):
            return 200, url, "application/rss+xml", "<rss><channel></channel></rss>"
        if url == "https://news.google.com/robots.txt":
            return 200, url, "text/plain", "User-agent: *\nDisallow: /rss/search\n"
        return transport(url, headers, timeout)

    fetch.set_transport(empty_news_feeds)
    cid = profile.create_company("Acme", "https://acme.example")
    run, res = pipeline.start("research", cid, background=False)
    log = db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    assert res["status"] == "success"
    assert "News feeds returned no usable articles" in log
    assert "using 4 results from the fake news query" in log
    assert "WARNING: News feeds returned" not in log
    assert db.q1("SELECT COUNT(*) n FROM research_docs WHERE company_id=? AND kind='search'", [cid])["n"] > 0


def test_missing_optional_news_does_not_make_research_partial(env, monkeypatch):
    monkeypatch.setenv("NEWS_PROVIDER", "gdelt")
    transport = env["web"].transport
    web_search = search.web_search

    def no_news_feed_or_search(url, headers, timeout):
        if url.startswith("https://api.gdeltproject.org/") or url.startswith("https://www.bing.com/news/"):
            return 200, url, "application/rss+xml", "<rss><channel></channel></rss>"
        if url == "https://news.google.com/robots.txt":
            return 200, url, "text/plain", "User-agent: *\nDisallow: /rss/search\n"
        return transport(url, headers, timeout)

    monkeypatch.setattr(fetch, "_transport", no_news_feed_or_search)
    monkeypatch.setattr(search, "web_search", lambda query, n: [] if query.endswith(" news") else web_search(query, n))
    cid = profile.create_company("Acme", "https://acme.example")
    run, res = pipeline.start("research", cid, background=False)
    log = db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    assert res["status"] == "success"
    assert "News feeds returned no usable articles" in log
    assert "WARNING: News feeds returned" not in log


def test_interview_is_one_at_a_time_and_editable(env):
    cid = _setup_company()
    h = interview.history(cid)
    assert len(h) == 10 and len({x["topic"] for x in h}) == 10, "each core question covers a different topic"
    assert sum(x["skipped"] for x in h) == 1
    assert profile.get_company(cid)["stage"] == "interviewed"
    founder = [f for f in profile.facts(cid) if f["status"] == "founder"]
    assert founder, "answers are folded into the profile"
    qa = h[0]
    interview.edit_answer(cid, qa["id"], "Edited: focus on Germany")
    vals = [f["value"] for f in profile.facts(cid) if f["evidence"] == f"interview:{qa['id']}"]
    assert any("Germany" in v for v in vals) and not any("Answer 0" in v for v in vals)


def test_full_flow_stack_crawl_analysis_brief(env):
    cid = _setup_company()
    run, res = pipeline.start("discovery", cid, True, background=False)
    assert res["status"] in ("success", "partial")
    assert "Reddit" not in db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    comps = db.q("SELECT * FROM competitors WHERE company_id=?", [cid])
    names = {c["name"] for c in comps}
    assert "RivalOne" in names, names
    assert "Unreal Corp" not in names, "unreachable, unverifiable suggestions are dropped"
    assert "Listicle" not in names
    srcs = db.q("SELECT * FROM sources WHERE company_id=?", [cid])
    assert not any(s["kind"] == "reddit" for s in srcs)
    assert all(s["reason"] for s in srcs if s["status"] == "approved")
    cats = {s["category"] for s in srcs if s["status"] == "approved"}
    assert cats == {"customers", "competitors", "market", "internal"}
    blocked = [s for s in srcs if s["url"].startswith("https://rival-two.example")]
    assert blocked and all(s["status"] == "rejected" and s["health"] == "blocked" for s in blocked)

    run, res = pipeline.start("weekly", cid, background=False)
    assert res["status"] in ("success", "partial"), db.q1("SELECT log, error FROM runs WHERE id=?", [run.id])
    recs = db.q("SELECT * FROM records WHERE company_id=?", [cid])
    assert len(recs) >= 8
    assert not any("blog/old" in r["url"] for r in recs), "items older than the lookback window are not collected"
    assert any(r["canonical_id"] for r in recs), "near-duplicate headlines are linked"
    sigs = db.q("SELECT * FROM signals WHERE company_id=?", [cid])
    assert sigs and all(any(e["verified"] for e in json.loads(s["evidence_json"])) for s in sigs)
    assert any(s["is_theme"] and s["category"] == "customers" for s in sigs), "customer themes from app reviews"
    gov = [s for s in sigs if "Graduate Route" in s["headline"]]
    assert gov and gov[0]["verification"].startswith("verified"), "official source → verified label"
    b = db.q1("SELECT * FROM briefs WHERE company_id=?", [cid])
    md = b["markdown"]
    for section in ["Executive Summary", "Customer Signals", "Competitor Intelligence", "Market Intelligence",
                    "Internal Business Intelligence", "Opportunities Identified", "Risks & Threats",
                    "Recommended Actions for This Week", "What We Should Watch", "Source Appendix"]:
        assert section in md, section
    assert "Invented item" not in md and "Uncited action" not in md and "[S99]" not in md and "[S77]" not in md
    assert json.loads(b["validation_json"])["uncited_items_removed"] == 2
    assert "No internal data has been uploaded" in md
    assert "Only 1 opportunity is supported" in md, "fewer than 3 opportunities is stated, not padded"
    assert "https://gov.example/news/2026/graduate-route-review-announced" in md
    assert db.q("SELECT * FROM actions WHERE brief_id=?", [b["id"]])
    assert "<script" not in b["html"]

    # second crawl: nothing new is duplicated; changed pricing page is detected
    env["web"].add("https://rival-one.example/pricing", "<html><body><main><p>Premium counselling plan now costs INR 39,999 per "
                   "student including visa filing and accommodation support.</p><p>Basic plan is free. New: pay in 6 EMIs with "
                   "zero interest for all UK applicants starting this month.</p></main></body></html>")
    n_before = len(recs)
    run, res = pipeline.start("monitor", cid, background=False)
    changed = db.q("SELECT * FROM records WHERE company_id=? AND kind='changed'", [cid])
    assert len(changed) == 1 and "39,999" in changed[0]["text"]
    assert db.q1("SELECT COUNT(*) n FROM records WHERE company_id=?", [cid])["n"] == n_before + 1

    # second brief only covers the new period
    run, res = pipeline.start("brief", cid, background=False)
    b2 = db.q("SELECT * FROM briefs WHERE company_id=? ORDER BY id", [cid])[-1]
    assert b2["id"] != b["id"]


def test_internal_upload(env, tmp_path):
    cid = _setup_company()
    from signalstack import internal
    csv = "deal,stage,lost_reason\nRiya,lost,Chose RivalOne because cheaper\nAmit,lost,Chose RivalOne because cheaper\n"
    uid = internal.save_upload(cid, "crm.csv", csv.encode(), "CRM lost deals", is_sample=True)
    run, res = pipeline.start("ingest", cid, uid, background=False)
    assert res["insights"] == 1
    s = db.q1("SELECT * FROM signals WHERE company_id=? AND category='internal'", [cid])
    assert "SAMPLE" in s["verification"]


def test_monthly_audit_and_reassess(env):
    cid = _setup_company()
    pipeline.start("discovery", cid, True, background=False)
    pipeline.start("weekly", cid, background=False)
    env["web"].add("https://gov.example/news", "gone", status=404)
    db.ex("UPDATE sources SET consecutive_failures=2 WHERE url='https://gov.example/news'")
    run, res = pipeline.start("monthly_audit", cid, background=False)
    a = db.q1("SELECT * FROM audits WHERE id=?", [res["audit_id"]])
    rep = json.loads(a["report_json"])
    assert any(f["issue"] == "dead" for f in rep["findings"])
    res2 = audit.apply_audit(a["id"])
    assert res2["removed"] >= 1
    assert db.q1("SELECT status FROM sources WHERE url='https://gov.example/news'")["status"] == "removed"

    # change business context, then reassess
    q = interview.history(cid)[1]
    interview.edit_answer(cid, q["id"], "We are pivoting to Canada only")
    run, res = pipeline.start("reassess", cid, background=False)
    ra = db.q1("SELECT * FROM audits WHERE id=?", [res["audit_id"]])
    assert ra["kind"] == "reassess" and "Canada" in ra["markdown"]
    assert json.loads(ra["report_json"])["diff"], "the context diff is recorded"


def test_scheduler_computes_and_runs_due(env):
    cs = profile.DEFAULT_SETTINGS | {"timezone": "Asia/Kolkata", "briefing_day": "mon", "briefing_time": "07:30"}
    after = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)  # Tuesday
    nxt = scheduler.compute_next("weekly_brief", cs, after)
    assert nxt.isoformat() == "2026-12-07T02:00:00+00:00"   # Monday 07:30 IST
    a = scheduler.compute_next("monthly_audit", cs | {"audit_day": 31}, datetime(2027, 2, 10, tzinfo=timezone.utc))
    assert a.date().isoformat() == "2027-02-28"
    cid = _setup_company()
    pipeline.start("discovery", cid, True, background=False)
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(microsecond=0).isoformat()
    db.ex("UPDATE schedules SET next_run_at=? WHERE company_id=? AND kind='weekly_brief'", [past, cid])
    done = scheduler.run_due()
    assert [d["kind"] for d in done] == ["weekly_brief"]
    r = db.q1("SELECT * FROM runs WHERE company_id=? AND kind='weekly' ORDER BY id DESC", [cid])
    assert r["trigger"] == "scheduled" and r["status"] in ("success", "partial")
    sch = db.q1("SELECT * FROM schedules WHERE company_id=? AND kind='weekly_brief'", [cid])
    assert sch["next_run_at"] > past and db.q1("SELECT COUNT(*) n FROM briefs WHERE company_id=?", [cid])["n"] == 1


def test_failed_scheduled_run_is_visible(env):
    cid = _setup_company()
    pipeline.start("discovery", cid, True, background=False)
    from signalstack import llm

    def broken(*a, **k):
        raise llm.LLMError("quota exhausted")
    llm.set_override(broken)
    db.ex("UPDATE schedules SET next_run_at=? WHERE company_id=? AND kind='weekly_brief'",
          [(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), cid])
    db.ex("DELETE FROM llm_cache")
    db.ex("UPDATE records SET analysed=0")
    scheduler.run_due()
    r = db.q1("SELECT * FROM runs WHERE company_id=? AND kind='weekly' ORDER BY id DESC", [cid])
    assert r["status"] == "failed" and "quota" in r["error"]
