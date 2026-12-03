"""Offline test doubles: a fake web (transport + search) and a deterministic fake LLM.

These exist ONLY for automated tests so the pipeline mechanics (robots, dedupe, change detection, quote
verification, citation validation, scheduling, UI) can be exercised without network access. They are never used
by the application at runtime."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote_plus, urlparse

from signalstack.search import SearchResult


def _d(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def rfc822(dt: datetime) -> str:
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


class FakeWeb:
    def __init__(self):
        self.pages: dict[str, tuple[int, str, str]] = {}
        self.hits: list[str] = []
        now = datetime.now(timezone.utc)
        self.add("https://acme.example/robots.txt", "User-agent: *\nDisallow: /private\n", "text/plain")
        self.add("https://acme.example/", """<html><head><title>Acme Study Abroad</title>
<meta name="description" content="Acme helps Indian students get admitted to UK and Canadian universities.">
</head><body><nav><a href="/about">About us</a><a href="/pricing">Pricing</a><a href="/private/x">Secret</a>
<a href="https://apps.apple.com/in/app/acme/id123456789">App</a></nav>
<main><h1>Study in the UK with Acme</h1><p>Acme helps Indian students get admitted to UK and Canadian universities with free counselling.</p>
<p>We partner with over 80 universities and earn commission from partner universities.</p></main></body></html>""")
        self.add("https://acme.example/about", "<html><head><title>About Acme</title></head><body><article><p>Founded in 2014, Acme "
                 "is a study-abroad platform connecting students in India with universities in the United Kingdom.</p>"
                 "<p>Our counsellors guide students through applications, visas and accommodation.</p></article></body></html>")
        self.add("https://acme.example/pricing", "<html><head><title>Pricing</title></head><body><main><p>Counselling is free "
                 "for students; universities pay us a placement fee for every enrolled student.</p></main></body></html>")
        # competitor 1: crawlable, has feed, pricing and careers
        self.add("https://rival-one.example/robots.txt", "User-agent: *\nAllow: /\n", "text/plain")
        self.add("https://rival-one.example/", """<html><head><title>RivalOne — study abroad counselling</title>
<link rel="alternate" type="application/rss+xml" href="/feed.xml"></head><body>
<a href="/pricing">Plans and pricing</a><a href="/careers">Careers</a>
<main><p>RivalOne offers AI-powered university shortlisting and visa support for Indian students going to the UK.</p></main></body></html>""")
        self.add("https://rival-one.example/pricing", "<html><body><main><p>Premium counselling plan costs INR 49,999 per student "
                 "including visa filing.</p><p>Basic plan is free.</p></main></body></html>")
        self.add("https://rival-one.example/careers", "<html><body><main><p>We are hiring counsellors in Hyderabad and a Head of Canada "
                 "partnerships to expand our university network.</p></main></body></html>")
        self.add("https://rival-one.example/feed.xml", f"""<?xml version="1.0"?><rss version="2.0"><channel><title>RivalOne blog</title>
<item><title>RivalOne launches free IELTS coaching for UK applicants</title><link>https://rival-one.example/blog/free-ielts-coaching-launch</link>
<pubDate>{rfc822(_d(3))}</pubDate><description>RivalOne today announced free IELTS coaching for all students applying to UK universities through its platform.</description></item>
<item><title>RivalOne raises Series B to expand into Canada</title><link>https://rival-one.example/blog/series-b-canada-expansion</link>
<pubDate>{rfc822(_d(10))}</pubDate><description>The company raised a Series B round and will open offices to recruit students for Canadian colleges.</description></item>
<item><title>Old post from last year</title><link>https://rival-one.example/blog/old</link><pubDate>{rfc822(_d(400))}</pubDate><description>old</description></item>
</channel></rss>""", "application/rss+xml")
        # competitor 2: robots.txt blocks everything
        self.add("https://rival-two.example/robots.txt", "User-agent: *\nDisallow: /\n", "text/plain")
        self.add("https://rival-two.example/", "<html><body>Rival two</body></html>")
        # market authority with dated articles
        self.add("https://gov.example/robots.txt", "", "text/plain", status=404)
        self.add("https://gov.example/news", """<html><head><title>Home Office news</title></head><body><main>
<a href="/news/2026/graduate-route-review-announced">Government announces review of the Graduate Route visa</a>
<a href="/news/2026/dependants-rule-update-for-students">Update to dependants rules for international students</a>
</main></body></html>""")
        self.add("https://gov.example/news/2026/graduate-route-review-announced", f"""<html><head><title>Graduate Route review announced</title>
<meta property="article:published_time" content="{_d(2).isoformat()}"></head><body><article>
<p>The Home Office announced a review of the Graduate Route, which lets international students work for two years after graduating.</p>
<p>The review will report within six months and may shorten the route to 18 months.</p></article></body></html>""")
        self.add("https://gov.example/news/2026/dependants-rule-update-for-students", f"""<html><head><title>Dependants rule update</title>
<meta property="article:published_time" content="{_d(5).isoformat()}"></head><body><article>
<p>Postgraduate taught students will continue to be unable to bring dependants, the department confirmed.</p></article></body></html>""")
        self.add("https://news.google.com/robots.txt", "User-agent: *\nAllow: /rss\n", "text/plain")
        self.add("https://itunes.apple.com/robots.txt", "", "text/plain", status=404)
        # a client-side rendered site with a sitemap
        self.add("https://spa.example/robots.txt", "User-agent: *\nAllow: /\nSitemap: https://spa.example/sitemap.xml\n", "text/plain")
        self.add("https://spa.example/", "<html><head><title>Spa</title></head><body><div id='root'></div><script src='/app.js'></script></body></html>")
        self.add("https://spa.example/sitemap.xml", "<?xml version='1.0'?><urlset><url><loc>https://spa.example/about-us</loc></url>"
                 "<url><loc>https://spa.example/pricing</loc></url><url><loc>https://spa.example/blog/2026/a/b/post</loc></url></urlset>",
                 "application/xml")
        self.add("https://spa.example/about-us", "<html><body><div id='root'></div></body></html>")
        self.add("https://spa.example/pricing", "<html><body><div id='root'></div></body></html>")

    def add(self, url, text, ctype="text/html", status=200):
        self.pages[url] = (status, ctype, text)

    def news_feed(self, url: str) -> str:
        q = unquote_plus(parse_qs(urlparse(url).query).get("q", [""])[0]).replace(" when:30d", "").replace(" when:365d", "")
        q_clean = q.replace('"', "")
        items = [
            (f"{q_clean}: UK universities report record Indian applications - Times of India", "https://toi.example/a1", 1, "Times of India", "https://timesofindia.example"),
            (f"{q_clean}: UK universities report record Indian applications - Hindustan Times", "https://ht.example/a2", 1.2, "Hindustan Times", "https://ht.example"),
            (f"{q_clean} faces scrutiny over agent commissions - The PIE News", "https://pie.example/a3", 6, "The PIE News", "https://thepienews.example"),
            (f"Home Office publishes new sponsor guidance for {q_clean} - GOV.UK", "https://news.google.com/rss/articles/xyz-" + str(abs(hash(q)) % 9999), 2, "GOV.UK", "https://www.gov.uk"),
        ]
        body = "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{rfc822(_d(d))}</pubDate>"
                       f"<description>&lt;a href='{u}'&gt;{t}&lt;/a&gt;</description><source url='{su}'>{s}</source></item>"
                       for t, u, d, s, su in items)
        return f"<?xml version='1.0'?><rss version='2.0'><channel><title>News</title>{body}</channel></rss>"

    def appstore(self) -> str:
        return json.dumps({"feed": {"entry": [
            {"im:rating": {"label": "2"}, "title": {"label": "Counsellor never replied"},
             "content": {"label": "My counsellor never replied after I paid the deposit, very slow response times."},
             "updated": {"label": _d(4).isoformat()}, "id": {"label": "r1"}},
            {"im:rating": {"label": "1"}, "title": {"label": "Visa help was confusing"},
             "content": {"label": "The visa document checklist was confusing and my CAS was delayed by two weeks."},
             "updated": {"label": _d(6).isoformat()}, "id": {"label": "r2"}}]}})

    def transport(self, url, headers, timeout):
        self.hits.append(url)
        if url.startswith("https://news.google.com/rss/search"):
            return 200, url, "application/rss+xml", self.news_feed(url)
        if url.startswith("https://api.stackexchange.com/"):
            ts = int(_d(2).timestamp())
            return 200, url, "application/json", json.dumps({"items": [
                {"title": "Is the UK Graduate visa still 2 years for Indian students?", "link": "https://travel.stackexchange.com/q/1",
                 "creation_date": ts, "body": "<p>I am an Indian student. Is the UK Graduate visa still 2 years? My agent never replied.</p>"},
                {"title": "CAS delayed by university &mdash; what can I do?", "link": "https://travel.stackexchange.com/q/2",
                 "creation_date": ts - 3600, "body": "<p>My CAS was delayed by two weeks and my visa appointment is soon.</p>"}],
                "quota_remaining": 250})
        if url.startswith("https://itunes.apple.com/") and "customerreviews" in url:
            return 200, url, "application/json", self.appstore()
        base = url.split("#")[0]
        if urlparse(base).path == "":
            base += "/"
        if base in self.pages:
            st, ct, tx = self.pages[base]
            return st, base, ct, tx
        if base.endswith("/robots.txt"):
            return 404, base, "text/plain", ""
        if re.match(r"https://(toi|ht|pie)\.example/", base):
            return 200, base, "text/html", f"<html><head><title>Article</title></head><body><article><p>{'Full article text about Indian student applications to UK universities. ' * 12}</p></article></body></html>"
        return 404, base, "text/html", "not found"


def fake_search(query: str, n: int):
    return [
        SearchResult("Top alternatives to Acme for UK admissions", "https://listicle.example/acme-alternatives",
                     "Compare Acme with RivalOne and RivalTwo for study abroad counselling", "fake"),
        SearchResult("RivalOne — study abroad counselling", "https://rival-one.example/", "AI shortlisting for UK", "fake"),
        SearchResult("RivalTwo", "https://rival-two.example/", "Study abroad consultants", "fake"),
        SearchResult("Acme reviews", "https://reviews.example/acme", "Students review Acme counsellors", "fake"),
    ][:n]


# ------------------------------------------------------------------------------------------- fake LLM
class FakeLLM:
    def __init__(self):
        self.calls: list[str] = []
        self.qn = 0

    def __call__(self, task: str, system: str, user: str, tier: str) -> str:
        self.calls.append(task)
        fn = getattr(self, task.replace("-", "_"), None)
        if not fn:
            raise AssertionError(f"FakeLLM has no handler for task {task}")
        return json.dumps(fn(user))

    # research
    def profile_extract(self, u):
        docs = re.findall(r"\[(D\d+)\] \((\w+)\) (.*?)\nURL: (.*?)\n(.*?)(?=\n\[D\d+\]|\nReturn ONLY|\Z)", u, re.S)
        facts = []
        if docs:
            did, _, _, _, text = docs[0]
            words = " ".join(text.split()[:8])
            facts.append({"field": "company_summary", "value": "Study-abroad counselling platform", "status": "verified",
                          "doc_id": did, "quote": words})
        facts += [{"field": "industry", "value": "International education", "status": "assumed"},
                  {"field": "geographies", "value": "India to UK", "status": "verified", "doc_id": "D1",
                   "quote": "this sentence does not exist anywhere"},
                  {"field": "keywords", "value": "UK student visa", "status": "assumed"},
                  {"field": "keywords", "value": "Indian students", "status": "assumed"},
                  {"field": "known_competitors", "value": "RivalOne", "status": "assumed"}]
        return {"facts": facts, "news_country_code": "IN", "research_gaps": ["Revenue mix by destination"]}

    def interview_question(self, u):
        remaining = re.findall(r"^- (\w+): ", u.split("Topics not yet covered")[1], re.M)
        topic = remaining[0] if remaining else "decisions"
        company = re.search(r"founder of (.*?) to configure", u).group(1)
        self.qn += 1
        return {"mode": "new", "topic": topic,
                "question": f"For {company}, regarding {topic.replace('_', ' ')} (item {self.qn}), what should we know?",
                "rationale": f"Research did not cover {topic}"}

    interview_question_retry = interview_question

    def interview_extract(self, u):
        ans = re.search(r"Answer: (.*?)\n", u).group(1)
        return {"updates": [{"field": "growth_priorities", "value": ans[:80], "mode": "append"}],
                "competitor_names": ["RivalOne"] if "RivalOne" in ans else []}

    # discovery
    def competitor_plan(self, u):
        return {"queries": ["alternatives to Acme", "study abroad consultants India UK"],
                "suggestions": [{"name": "Unreal Corp", "url": "https://does-not-exist.example/", "why": "guess"}]}

    def competitor_candidates(self, u):
        out = [{"name": "RivalOne", "url": "https://rival-one.example/", "kind": "direct", "evidence": ["R2"], "origin": "search"},
               {"name": "RivalTwo", "url": "https://rival-two.example/", "kind": "direct", "evidence": ["R3"], "origin": "search"},
               {"name": "Unreal Corp", "url": "https://does-not-exist.example/", "kind": "direct", "evidence": [], "origin": "suggested"},
               {"name": "Listicle", "url": "https://listicle.example/acme-alternatives", "kind": "adjacent", "evidence": ["R1"], "origin": "search"}]
        return {"candidates": out}

    def competitor_verify(self, u):
        ids = re.findall(r"\[(K\d+)\] (.*?) —", u)
        return {"verdicts": [{"id": k, "relevant": "Listicle" not in n, "overlap": 4, "kind": "direct",
                              "description": f"{n} does study-abroad counselling", "why_it_matters": f"{n} targets the same Indian students",
                              "news_query": f'"{n}"'} for k, n in ids]}

    def source_evaluate(self, u):
        ids = re.findall(r"\[(C\d+)\] category=(\w+)", u)
        return {"verdicts": [{"id": c, "specific": 4, "credible": 4, "keep": True,
                              "reason": f"Tracks {cat} developments affecting Indian applicants to UK universities"} for c, cat in ids]}

    def customer_plan(self, u):
        return {"pain_queries": ["UK student visa delay"], "subreddits": ["Indians_StudyAbroad"], "forum_queries": [],
                "stackexchange_sites": ["travel"],
                "hn_relevant": False, "hn_queries": []}

    def market_plan(self, u):
        return {"topics": [{"topic": "UK Graduate Route policy", "type": "regulatory", "query": "Graduate Route visa", "why": "Changes demand"},
                           {"topic": "UK university finances", "type": "industry", "query": "UK university finances international", "why": "Partners"}],
                "authorities": [{"name": "Home Office news", "url": "https://gov.example/news", "why": "Primary source for visa rules"}]}

    # analysis
    def triage(self, u):
        return {"items": [{"id": f"R{i}", "relevance": 4, "significance": 3, "competitor": None}
                          for i in re.findall(r"\[R(\d+)\]", u)]}

    def analyse(self, u):
        out = []
        for rid, title in re.findall(r"\[R(\d+)\].*?\nTITLE: (.*?)\n", u, re.S):
            out.append({"id": f"R{rid}", "significant": True, "headline": title[:90], "what_happened": f"Reported: {title}",
                        "event_date": None, "evidence_quotes": [title[:60]], "is_primary_source": "gov" in u,
                        "competitor_name": "RivalOne" if "RivalOne" in title else None, "business_area": "regulation",
                        "signal_type": "threat" if "review" in title.lower() else "opportunity", "relevance": 4, "impact": 4,
                        "urgency": 3, "why_it_matters": "Could change demand from Indian students for UK programmes.",
                        "suggested_action": "Brief counsellors and update the UK visa FAQ for students this week."})
        return {"analyses": out}

    def customer_themes(self, u):
        items = re.findall(r"\[R(\d+)\] \(.*?\) (.*?)\n", u)
        rid, title = items[0]
        return {"themes": [{"theme": "Slow counsellor responses", "kind": "complaint", "sentiment": "negative",
                            "description": "Students report slow replies and delays", "quotes": [{"record_id": f"R{rid}", "quote": title[:40]}],
                            "record_ids": [f"R{r}" for r, _ in items], "why_it_matters": "Response time drives conversion",
                            "suggested_action": "Set a 24h response SLA for paid students", "relevance": 4, "impact": 4, "urgency": 4}]}

    def brief_synthesis(self, u):
        ids = re.findall(r"^\[(S\d+)\]", u, re.M)
        a = ids[:2] or ["S1"]
        return {"executive_summary": [{"headline": "Graduate Route under review", "detail": "Policy risk for UK demand.", "signal_ids": a[:1]},
                                      {"headline": "Invented item", "detail": "should be removed", "signal_ids": ["S99"]}],
                "opportunities": [{"title": "Position Canada as a hedge", "evidence": "RivalOne expanding to Canada", "impact": "Diversify",
                                   "next_step": "Draft Canada counselling page", "priority": "High", "signal_ids": a}],
                "risks": [{"title": "UK post-study work may shrink", "possible_impact": "Lower UK demand", "urgency": "High", "signal_ids": a[:1]}],
                "actions": [{"action": "Brief counsellors on Graduate Route review", "reason": "Students will ask", "owner": "Head of Counselling",
                             "priority": 1, "signal_ids": a[:1]},
                            {"action": "Uncited action", "reason": "none", "owner": "CEO", "priority": 2, "signal_ids": []},
                            {"action": "Monitor the market closely and stay ahead", "reason": "generic", "owner": "CEO",
                             "priority": 3, "signal_ids": a[:1]}],
                "watch": [{"item": "Graduate Route review outcome", "why": "Six-month timeline", "signal_ids": a[:1]}],
                "section_notes": {"market": "Policy is the key driver this week [S1] [S77].", "customers": "", "competitors": "", "internal": ""}}

    def brief_rewrite(self, u):
        items = re.findall(r"^(\d+)\. \((\w+)\) (.*?)\n   evidence: \[S\d+\] (.*?) —", u, re.M)
        return {"items": [{"index": int(i), "drop": False, "text": f"Prepare a response to: {headline}"} for i, _, _, headline in items]}

    def internal_insights(self, u):
        data = u.split("DATA (")[1].split("\n", 1)[1]
        first = data.strip().splitlines()[0]
        return {"insights": [{"type": "lost_deal_reason", "title": "Lost to cheaper competitor", "description": "Deals lost on price",
                              "quotes": [first[:50]], "occurrences": 3, "why_it_matters": "Price objection", "suggested_action": "Offer EMI",
                              "relevance": 4, "impact": 4, "urgency": 3}]}

    def reassess(self, u):
        ids = re.findall(r"^\[(\d+)\] (\w+) \|", u, re.M)
        comps = re.findall(r"^\[(\d+)\] (.*?) —", u.split("CURRENT COMPETITORS:")[1], re.M)
        return {"change_summary": "The company now focuses on Canada instead of the UK.",
                "sources": [{"id": i, "decision": "remove" if n == 0 else "keep", "reason": "UK-only" if n == 0 else "still relevant"}
                            for n, (i, _) in enumerate(ids)],
                "competitors": [{"id": i, "decision": "keep", "reason": "Also in Canada"} for i, _ in comps],
                "new_focus": ["Canadian study permit caps"]}
