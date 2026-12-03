# Signal Stack: Technical Documentation

## 1. Architecture

```
            ┌──────────── Flask dashboard (server-rendered) ────────────┐
 founder ──▶│ setup · profile · interview · stack · sources · feed ·    │
            │ records · briefs · internal · audits · runs · settings    │
            └───────────────┬───────────────────────────┬──────────────┘
                            │ pipeline.start(kind)       │ scheduler thread / POST /cron/tick
                            ▼                            ▼
 research → interview → discovery ─▶ crawler ─▶ analysis ─▶ ranking ─▶ brief ─▶ delivery
     │                      │           │           │                    │
     └──── llm.py (free tiers, JSON-validated) ─────┴───── fetch.py (robots, rate limits) ── web
                                         SQLite (WAL): every fact, source, check, record, signal,
                                         brief, action, audit and run is persisted
```

* **One process** runs the web app, the background jobs (threads) and the scheduler. There is no broker and no paid
  infrastructure, and it deploys as a single Docker container.
* **SQLite** (`schema.sql`) stores the history: `records` (everything collected), `source_checks` (every visit),
  `page_snapshots` (for change detection), `signals`, `briefs`, `actions`, `audits` and `runs`.
* **Every run** (manual, scheduled or cron) is a row in `runs` with a live log, stats and the traceback if it fails.
  Unacknowledged failures appear as a banner on every page.

**Why these choices:** Flask and SQLite keep the system to a single deployable process that a free VM can host. The
LLM layer is provider-agnostic so the free tier can be swapped (Gemini → Groq → OpenRouter → Cerebras → local
Ollama) without code changes.

## 2. Company understanding & adaptive interview

* **Research** (`research.py`): the crawler reads the homepage and up to 10 internal pages, ranked by generic URL hints
  such as about, pricing, services and programmes, and always within robots.txt. It adds 4 web searches and a
  news-feed search for the company name. Each document gets an ID such as `[D3]`. The LLM extracts profile facts and
  must give `doc_id` plus a verbatim quote for anything marked *verified*. Many company sites render their content
  with JavaScript. When the plain HTML is thin and Playwright is installed (open source), the page is re-read in
  headless Chromium under the same robots.txt and politeness rules. Rendering is never used to get past a block or a
  login. When the homepage exposes few links, the site's sitemap (from robots.txt `Sitemap:` or `/sitemap.xml`)
  supplies candidate pages, and section pages are preferred over individual blog posts. **The code checks every quote** against the
  stored text: a 5–20-word quote must match after normalisation, or meet the quote check's ≥85% word and window
  similarity threshold.
  Claims that fail are downgraded to *assumed*, and the run log reports how many were downgraded. The model also
  lists *research gaps* for the interview to close.
* **Interview** (`interview.py`): there are 10 core topics: revenue lines, best customers, problems, why-us,
  competitors, market changes, material risks, 6–12-month priorities, internal data and decisions to support. Each
  turn sends the profile (with provenance), the gaps, the full Q&A so far and the uncovered topics, and asks for **one**
  question. The question must reference company specifics or test an assumption, and comes with a "why I'm asking"
  rationale. A follow-up (up to 3) is allowed when the last answer was vague or revealing. Repeats are rejected
  (Jaccard > 0.6 triggers a regeneration). Skips are stored. Each answer is folded into the profile as *founder*
  facts tagged `interview:<id>`, so **editing an answer re-derives exactly those facts**. Because the questions are
  generated from each company's own research, different companies get different questions.

## 3. Source discovery & justification (`discovery.py`)

Nothing is hard-coded for any company. For each category the LLM first writes a **plan**: search queries, customer
pain phrases, candidate communities, regulatory and industry topics, and authorities. The code then collects
**candidates** from real search results, the founder's answers and model suggestions.

* **Competitors.** Search queries ("alternatives to X", "X vs", category + geography) produce results `[R#]`. The LLM
  extracts candidate companies with evidence IDs, and directories and listicles are filtered out. Each candidate's
  **homepage is fetched live**, and a second LLM pass judges relevance and overlap (1–5) from that live excerpt. The
  5–10 best are kept, each with a description, a "why it matters" note, its origin (search, founder or verified model
  suggestion) and an evidence link. Unverifiable suggestions are dropped. For each competitor the system then
  discovers: a news-search feed with a disambiguated query, a homepage change monitor, its blog or news RSS
  (`<link rel=alternate>`), its pricing page, its careers page (hiring signals) and App Store reviews when the
  homepage links an app.
* **Customers.** The system focuses on where customers discuss the *problem*, not mentions of the company: Reddit
  communities (through the **official OAuth API**, since reddit.com's robots.txt disallows crawling), Hacker News
  (official Algolia API) for technical audiences, **Stack Exchange** sites where customers ask questions (official
  API, no key needed for low volume), forums found by search, news about the customer problem, and App Store reviews
  of the company's own app.
* **Market.** There are 5–8 specific regulatory, industry, economic, technology or market topics (news-search feeds),
  plus official regulators, agencies, industry bodies and trade publications whose pages are probed for feeds or
  article listings.
* **Internal.** A built-in upload source.

**Every candidate is probed live** (`probe`): reachability, robots.txt, item count, latest item date and sample
titles. An LLM evaluator scores **Specific** and **Credible** (1–5) *from the live sample titles* and writes the
**reason for inclusion**. **Recent** is computed from the latest item date, not by the model. The score is
`0.45·Specific + 0.30·Credible + 0.25·Recent`. Candidates that are recommended (keep and score ≥ 3.0) are
*proposed*, and nothing is crawled until the founder approves it in the Source Manager. Sources that are blocked
or unreachable are stored as *rejected* with the reason, so the decision stays visible. Manually added sources go
through the same probe and evaluation.

## 4. Crawling & monitoring (`crawler.py`, `fetch.py`)

* **Politeness:** robots.txt is checked for every page (RFC 9309: a 4xx means allowed; a 5xx or no response means
  disallowed) and Crawl-delay is honoured. There is a default delay of ≥2 s per host with one request at a time per
  host, plus published per-API delays (GDELT 5.5 s, for example). The crawler sends a descriptive User-Agent, caps
  size (3 MB) and time, never sends cookies and never bypasses logins. Documented APIs (GDELT, HN Algolia, Reddit
  OAuth, iTunes RSS) are used under their own terms.
* **Source types:** RSS/Atom (parsed with lxml, so no extra dependency), news-search feeds (Google News RSS when its
  robots.txt allows, otherwise GDELT DOC 2.0), web pages, HN, Reddit and App Store reviews.
* **New vs changed:** on the first visit only items inside the lookback window are kept (30 days by default), and
  undated backfill is not taken. Later visits collect items published since the last check. Listing pages are diffed
  for new article links, and each new article is fetched for its text and date. Monitored pages (pricing, careers,
  homepage) are hashed and diffed: a change of more than 150 characters with similarity below 0.98 becomes a
  `changed` record containing the added and removed lines.
* **Original publisher:** for aggregated news (Google News, GDELT), the original publisher's domain is stored
  separately (`records.publisher_domain`). Credibility and the "official source" label therefore depend on who
  published the story, not on the aggregator.
* **De-duplication:** exact duplicates are caught by `UNIQUE(company, content_hash)` on the normalised URL (tracking
  parameters stripped). Near-duplicates (the same story from several outlets) are caught by title similarity above
  0.88 over the last 30 days and are linked through `canonical_id` rather than analysed twice.
* **Health:** every visit writes to `source_checks` and updates the source's health (ok, failing, dead, blocked or
  stale), its consecutive failures, item counts and the date of its last new item.

## 5. AI analysis (`analysis.py`)

1. **Triage:** a fast model scores each new record's *relevance* and *significance* (0–5) against the profile, in
   batches of 20. When there are more records than the cap, they are pre-sorted by keyword match and the remainder
   is deferred to the next run, which the log records.
2. **Enrichment:** when a relevant record is only a short snippet, the system fetches the full article (within
   robots.txt).
3. **Per-development analysis** (batches of 3) uses a strict schema. **What happened** contains facts only.
   **Evidence quotes** must be verbatim and are machine-checked. **Why it matters** is labelled as interpretation and
   tied to the company's priorities and decisions. The schema also records the business area,
   opportunity/threat/neutral, relevance, impact and urgency, and a concrete **suggested action**. An analysis with
   no quote that matches the stored text is **discarded**.
4. **Customer themes** group customer-voice items into recurring complaints, questions, unmet needs, alternatives
   considered and expectations, with verbatim customer quotes (also verified) and the number of items behind each.
5. **Internal intelligence** (`internal.py`): uploads are chunked (40 rows, a set of PDF pages, or 6,000 characters),
   insights are extracted with quotes and occurrence counts, and similar insights are merged across chunks.

**Verification labels describe the source, not model confidence.** The possible labels are: *verified —
primary/official* (the record comes from the entity's own monitored page or feed, or from an official domain),
*reported — <publisher>*, *customer-reported (unverified claim)*, *internal data*, and *unverified — evidence not
matched*.

## 6. Ranking (`ranking.py`)

`score = 100 × (0.25·relevance + 0.25·impact + 0.15·urgency + 0.15·source credibility + 0.10·recency + 0.10·novelty)`

* The LLM judges relevance, impact and urgency. The code computes the other inputs:
  * **Source credibility** is 5 for official domains and 2.5 for community voices. Otherwise it is the evaluator's
    credibility score for the source, capped at 3.5 for aggregated news.
  * **Recency** decays exponentially with a 14-day half-life.
  * **Novelty** is 1 minus the highest similarity to headlines from earlier runs, so repeats are flagged as follow-ups.
* **Source reliability**, **evidence strength** (verified quotes, full text, primary source, number of
  corroborating records) and **strategic relevance** are stored and shown **separately**. Evidence strength is never
  folded into "truth".
* Each signal carries a human-readable `score_explanation`, which the feed shows when you hover over the score.

## 7. Monday Morning Brief (`brief.py`)

* The **period** runs from the previous brief to now. The first brief covers the lookback window.
* The highest-ranked signals in each category get IDs (`S1…Sn`). **Category sections are rendered
  deterministically** from stored data in this order: what happened (facts), evidence (verbatim quote, link, date),
  analysis, and what to consider.
* The LLM writes **only the cross-cutting synthesis**: the executive summary (top 5), opportunities (evidence, impact,
  next step, priority), risks (impact, urgency), this week's actions (reason, suggested owner), the watch list and
  short notes for each section. **Every item must cite valid signal IDs.** Items without valid citations are
  removed, invalid inline citations are stripped, and the removal count is printed in the brief's *Coverage &
  Limitations* section. If the evidence supports fewer than three opportunities, the brief says so rather than
  padding.
* **Specificity guard (against generic advice):** each action and opportunity is checked against a list of stock-advice
  patterns ("monitor the market", "leverage social media" and so on). It must also share concrete terms with its
  cited evidence or name the company or a competitor. Items that fail are sent back once to be rewritten against
  their evidence, and dropped if they are still generic. The counts appear in the brief.
* The Customer section summarises **sentiment** across themes. Each category reports how many collected items were
  **set aside as general or not material**, so general news is visibly kept apart from developments that matter.
* **Empty categories** say explicitly that nothing meaningful was detected, with the number of sources checked and
  items reviewed. Failing sources and any use of sample data are disclosed.
* The **Source Appendix** is built from the database, not the LLM. For each ID it lists the source, direct link,
  publication date, discovery date, evidence snippet, verification label, credibility and evidence strength.
* **Outputs:** an in-app view with action tracking (open, in progress, done or dismissed), Markdown export,
  e-mail-ready HTML export, print to PDF, and optional SMTP delivery. All crawled text is HTML-escaped and only
  http(s) links are kept.

## 8. Scheduling, audits & reliability

* **Two independent processes per company**, plus an optional monitoring crawl:
  * **Weekly brief** (day, time and IANA time zone): crawl → analyse → brief → deliver.
  * **Monthly Signal Stack audit** (day of month and time).
  * The monitoring crawl runs every N hours between briefs.

  Schedules persist in the `schedules` table. The **scheduler thread** ticks every 30 s and runs due jobs one at a
  time, which keeps usage within free-tier limits. A file lock guarantees a single scheduler. When the app was asleep,
  a missed run is **caught up once** and logged as late. For hosts that sleep, a GitHub Actions cron calls
  `POST /cron/tick` (protected by a secret). `python -m signalstack tick` does the same from a system cron. Failures
  are stored with their traceback and shown as dashboard banners. The **Trigger in 2 min** button proves the
  scheduler works end to end.
* **Monthly audit** (`audit.py`) re-probes every approved source and flags:
  * dead URLs (404/410, or repeated failures)
  * newly blocked sources (robots.txt)
  * inactive sources (no new items for more than 45 days)
  * declining relevance: the relevant share over the last 30 days is half or less of the share 30–120 days ago
  * persistently low relevance (fewer than 15% of at least 8 collected items were relevant)
  * duplicates (the same normalised URL, or near-identical news queries)

  It also runs discovery again to recommend new sources. The result is a source-health report with a one-click
  **Apply** button.
* **Context change:** the profile is snapshotted when the stack is built. **Reassess** diffs the current profile and
  answers against that snapshot, asks the model to decide keep or remove (with a reason) for every source and
  competitor, runs discovery again, and produces a **"What changed" report**: the change summary, new focus areas,
  sources and competitors to drop, new ones to add, and what was kept and why. Recommendations apply only after the
  founder approves them.
* **Crash recovery:** each run records the process that executes it. On start-up, runs left "running" by a process
  that no longer exists (after a restart, crash or host sleep) are marked failed and shown, so they never block new
  runs.
* **Model output handling:** before validation, the model's output is normalised to the schema. Numeric IDs become
  strings, "4.6" or "high" become clamped integer scores, labels are case-folded, a single value becomes a list, and
  nulls take their defaults. One malformed item in a batch is dropped rather than failing the whole call. This saves
  free-tier requests that would otherwise go on retries.
* **LLM reliability:** JSON-only output is validated against Pydantic schemas, and on failure the validation error
  is fed back for up to 3 attempts. Each provider has a minimum interval between calls. A 429 response triggers
  back-off with Retry-After. An exhausted daily quota disables that provider for 10 minutes and falls through to the
  next one. Responses are cached so re-runs cost nothing, and usage is logged and shown in Settings.

## 9. Known limitations

* Free LLM tiers limit volume, so a full setup takes a few minutes per company. Usage is roughly 40 "smart" and 15
  "fast" calls per company, plus about 17 smart calls for each weekly brief.
* Google News RSS links go through a Google redirect. The system attempts enrichment, and the publisher and date are
  still recorded.
* Without a web-search provider, discovery depends on founder answers and model suggestions, which are always
  verified live, so coverage is narrower.
* Reddit needs free API credentials. Sites that disallow crawling, such as most review platforms, are reported as
  blocked and not crawled.
* The dashboard has no user accounts. Set basic auth before exposing it publicly. Cross-site form posts are refused.
* SQLite plus one process suits a single team. Moving to Postgres and a job queue would be the next step for
  multi-tenant scale.
