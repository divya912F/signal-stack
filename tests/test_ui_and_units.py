import io

from signalstack import create_app, db, extract, interview, pipeline, profile, textutil


def test_quote_verification():
    text = "The Home Office announced a review of the Graduate Route, which lets students work for two years."
    assert textutil.quote_in_text("announced a review of the Graduate Route", text)
    assert textutil.quote_in_text("The Home Office announced a review of the graduate route", text)
    assert not textutil.quote_in_text("The Home Office abolished the Graduate Route", text)
    assert not textutil.quote_in_text("", text)


def test_feed_parsing_rss_and_atom():
    rss = """<rss><channel><item><title>A &amp; B</title><link>https://x.example/a</link>
    <pubDate>Mon, 30 Nov 2026 10:00:00 GMT</pubDate><description>&lt;p&gt;Hello&lt;/p&gt;</description>
    <source url="https://pub.example">Pub</source></item></channel></rss>"""
    it = extract.parse_feed(rss)[0]
    assert it.title == "A & B" and it.url == "https://x.example/a" and it.published.startswith("2026-11-30")
    assert it.summary == "Hello" and it.publisher == "Pub"
    atom = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link rel="alternate" href="https://y.example/t"/>
    <updated>2026-11-29T08:00:00Z</updated><summary>S</summary></entry></feed>"""
    it = extract.parse_feed(atom)[0]
    assert it.url == "https://y.example/t" and it.published.startswith("2026-11-29")


def test_html_parsing_dates_and_article_links():
    html = """<html><head><title>News</title><script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-11-20T09:00:00Z"}</script>
    </head><body><a href="/news/2026/some-long-article-slug-here">A long article headline about policy changes</a>
    <a href="/about">About</a></body></html>"""
    p = extract.parse_html(html, "https://site.example/news")
    assert p.published.startswith("2026-11-20")
    arts = extract.article_links(p)
    assert len(arts) == 1 and arts[0]["url"] == "https://site.example/news/2026/some-long-article-slug-here"


def test_all_dashboard_pages_render(env):
    app = create_app(start_scheduler=False)
    client = app.test_client()
    assert client.get("/").status_code == 200
    r = client.post("/companies", data={"name": "Acme", "url": "https://acme.example"})
    assert r.status_code == 302
    cid = db.q1("SELECT id FROM companies")["id"]
    import time
    for _ in range(50):  # research runs in a background thread
        if not db.q1("SELECT 1 FROM runs WHERE company_id=? AND status IN ('queued','running')", [cid]):
            break
        time.sleep(0.1)
    assert profile.get_company(cid)["stage"] == "researched"
    r = client.get(f"/c/{cid}/interview")
    assert r.status_code == 200 and b"Why I" in r.data
    q = interview.status(cid)["pending"]
    r = client.post(f"/c/{cid}/interview/answer", data={"qa_id": q["id"], "answer": "UK admissions counselling", "action": "answer"})
    assert r.status_code == 302
    while (q := interview.next_question(cid)):
        interview.answer(cid, q["id"], "answer")
    pipeline.start("discovery", cid, False, background=False)
    assert client.post(f"/c/{cid}/sources/approve-recommended").status_code == 302
    pipeline.start("weekly", cid, background=False)
    bid = db.q1("SELECT id FROM briefs")["id"]
    sid = db.q1("SELECT id FROM sources WHERE company_id=? AND status='approved' AND kind!='upload'", [cid])["id"]
    rid = db.q1("SELECT id FROM runs ORDER BY id DESC")["id"]
    pages = ["", "/profile", "/interview", "/stack", "/sources", f"/sources/{sid}", "/feed", "/feed?category=market&sort=score",
             "/records", "/briefs", f"/briefs/{bid}", "/internal", "/audits", "/settings", "/runs"]
    for p in pages:
        r = client.get(f"/c/{cid}{p}")
        assert r.status_code == 200, (p, r.status_code)
    assert client.get(f"/runs/{rid}").status_code == 200
    assert client.get(f"/runs/{rid}.json").json["status"] in ("success", "partial")
    r = client.get(f"/c/{cid}/briefs/{bid}/export.md")
    assert r.status_code == 200 and b"Monday Morning Brief" in r.data
    assert client.get(f"/c/{cid}/briefs/{bid}/export.html").status_code == 200
    # settings + schedule demo helper
    r = client.post(f"/c/{cid}/settings", data={"briefing_day": "mon", "briefing_time": "08:00", "timezone": "Asia/Kolkata",
                                                "audit_time": "06:00", "news_country": "IN", "email_to": "",
                                                "monitor_every_hours": "0", "audit_day": "1", "lookback_days": "30"})
    assert r.status_code == 302
    assert client.post(f"/c/{cid}/schedules/weekly_brief/soon").status_code == 302
    # upload
    r = client.post(f"/c/{cid}/internal/upload", data={"file": (io.BytesIO(b"a,b\n1,lost to RivalOne on price\n"), "crm.csv"),
                                                       "label": "crm", "is_sample": "1"}, content_type="multipart/form-data")
    assert r.status_code == 302
    # source removal + manual source status
    assert client.post(f"/c/{cid}/sources/{sid}/status", data={"status": "removed"}).status_code == 302
    assert db.q1("SELECT status FROM sources WHERE id=?", [sid])["status"] == "removed"
    for _ in range(100):  # let the background ingest finish before the test's database goes away
        if not db.q1("SELECT 1 FROM runs WHERE status IN ('queued','running')"):
            break
        time.sleep(0.1)
    # cron endpoint requires the secret
    assert client.post("/cron/tick").status_code == 403
    assert client.get("/health").json["ok"]


def test_untrusted_html_is_escaped(env):
    from signalstack.web import safe_markdown
    out = str(safe_markdown("**hi** <script>alert(1)</script> [x](javascript:alert(1))"))
    assert "<script>" not in out and "javascript:" not in out and "<strong>hi</strong>" in out
