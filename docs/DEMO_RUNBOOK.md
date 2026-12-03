# Demo Runbook, Video Script and Evidence Checklist

This runbook produces every deliverable from **real, live data**. None of the steps add data by hand, apart from
the founder's interview answers and the clearly labelled sample internal file.

## 0. One-time setup (10 min)

1. `pip install -r requirements.txt`, then `cp .env.example .env`.
2. Add `GEMINI_API_KEY`, plus `GROQ_API_KEY` as a fallback. Keep `USE_DDGS=1` (no key needed), or point `SEARXNG_URL` at a self-hosted SearXNG.
   Reddit credentials are optional. Reddit now approves new API apps manually, which can take days, so skip them if you are short on time.
3. Run `python -m signalstack doctor` and fix any FAIL lines. Reddit is optional. If a Gemini model ID fails,
   copy the current one from AI Studio into `.env`.
4. Optional, recommended for modern sites: `pip install playwright && playwright install chromium`.
5. Run `python -m signalstack serve` and open http://127.0.0.1:5000.
6. Check the sidebar footer. It should show your LLM provider(s), a web-search provider, and "Scheduler: tick … ago".

## 1. MeetUniversity, the mandatory demo (about 30–40 min including the interview)

1. **Company setup:** name `MeetUniversity`, URL `https://www.meetuniversity.com`, then **Research company**. Watch the
   live log as the website pages, search results and news are read.
2. **Intelligence Profile:** show *verified* facts (each with a **source** link) next to *assumed* ones, plus the
   research gaps.
3. **AI Interview:** answer the 10 questions. You are not the founder, so say in the video that the answers are
   **role-played from public information**, and use **Skip** for anything you cannot know, such as revenue mix.
   Point out the "Why I'm asking" line and any follow-up question. Edit one answer to show that the profile
   refreshes.
4. **Build Signal Stack:** this runs discovery, live probes and scoring, and takes a few minutes.
5. **Source Manager:** review the reasons and scores, then **Approve all recommended**. The target is **at least 20
   approved sources** across Customers, Competitors and Market. If discovery recommends fewer, approve individual
   proposed sources whose reasons make sense, or use **Add a source** for an official page you know of (for example a
   government visa-news page). Added sources are probed and scored like any other. Show a *rejected* source whose
   reason is "robots.txt disallows crawling".
6. **Signal Stack:** show the 5–10 competitor profiles (description, why it matters, origin and evidence link) and
   the four category tables with their reasons.
7. **Internal Data:** upload `samples/internal/SAMPLE_crm_lost_deals.csv` with **"Sample / illustrative data"
   ticked**.
8. **Overview → Run now: crawl → analyse → brief.** Watch the log: sources checked, new records, duplicates linked,
   triage, analysis and brief.
9. **Intelligence Feed:** filter by category and competitor, sort by score, and hover a score to see its breakdown.
   Point out *Facts* vs *Analysis* and the verification labels.
10. **Monday Brief:** walk through all 10 sections and the Source Appendix. Open some links, tick an action, and
    export Markdown and HTML.
11. **Audits:** click **Run audit now** to produce the source-health report.
12. **Settings:** click **Trigger in 2 min** on *Weekly Intelligence Brief*. About 2 minutes later, **Run History**
    shows a run with trigger `scheduled`. This is your scheduler proof.

## 2. Stress test: two more companies from different industries

Pick any two companies outside education, for example one fintech and one consumer (D2C) brand. Repeat steps 1–8
for each. Then compare them side by side, either in the video or as screenshots: the **interview questions**,
**competitors**, **customer sources**, **market sources** and the **brief** all differ. The questions are stored
per company in the AI Interview page.

## 3. Context-change test

For one of the three companies:

1. **AI Interview → Edit answer** on the growth-priorities or best-customers question. Make a real shift, for example
   "We're moving from B2C students to B2B partnerships with universities", or "We are expanding from the UK to
   Germany and Ireland".
2. **Audits & Changes → Reassess for changed context.**
3. Open the **What changed** report. It shows the change summary, new focus areas, sources no longer useful (with
   reasons), new competitors, new sources recommended, and sources kept (with reasons). Click **Apply
   recommendations**.

## 4. Export the deliverables

```bash
python -m signalstack export --out samples     # three *-monday-brief.md/.html + latest audit/reassessment reports
python -m signalstack stats > samples/minimum_targets_evidence.json
pytest -q > samples/test_results.txt
```

Take screenshots and save them to `samples/screenshots/`. Cover the profile, the interview, the stack, the Source
Manager (with a blocked source), the feed, the brief, Run History showing a `scheduled` run, the audit, the
context-change report and Settings.

## 5. Video script (about 8 minutes)

| Time | Show | Say |
|---|---|---|
| 0:00 | Home page | "Signal Stack turns a company name into a monitored intelligence system. Everything runs on free tiers." |
| 0:20 | Create MeetUniversity, live research log | Website pages, search results and news being read, all within robots.txt |
| 1:00 | Profile | Verified (quote-checked) vs assumed facts; research gaps |
| 1:40 | Interview, 3–4 questions + a skip + an edit | Questions come from the research, one at a time, with follow-ups |
| 2:40 | Build stack → Source Manager | Live probing, Specific/Credible/Recent scores, the reasons, the robots-blocked rejection, approval |
| 3:30 | Signal Stack: competitors | Found through search, verified against live homepages, with "why it matters" |
| 4:00 | Run now → log | Crawl, de-duplication, change detection, triage, analysis |
| 4:40 | Feed | Facts vs analysis, quote verification, score breakdown, filters |
| 5:20 | Monday Brief | Executive summary → actions → appendix, citation validation, the "nothing meaningful" wording |
| 6:30 | Other two companies | Different questions, competitors, sources and briefs |
| 7:10 | Context change → What changed | Sources dropped and added, with reasons |
| 7:40 | Settings, Run History, Audit | Scheduled run proof, failure banner, health report |

## 6. Mapping to the minimum working output

| Requirement | Where to show it |
|---|---|
| MeetUniversity fully configured + 2 more companies | Home page; `stats` output |
| 10-question adaptive interview | AI Interview page (per company) |
| 4 functioning categories | Signal Stack page; `stats → by_category` |
| ≥20 approved sources for MeetUniversity | Source Manager (approved tab); `stats` |
| 5–10 competitor profiles | Signal Stack → Competitors |
| ≥30 collected records across demos | Collected Records; `stats → TOTAL collected records` |
| Evidence and links for every development | Feed + brief Source Appendix |
| One brief per company | Monday Brief; `samples/*-monday-brief.*` |
| Weekly scheduler | Settings → Trigger in 2 min → Run History (`scheduled`) |
| Monthly source-health audit | Audits page; `samples/*-monthly-report.md` |
| Source add/remove | Source Manager |
| Historical crawl and brief records | Source page → check history; Collected Records; brief list |

If a category has genuinely no new developments for a company, the brief says so. That is expected behaviour, not
a gap, and the evaluation criteria reward it over invented news.
