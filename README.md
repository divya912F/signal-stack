# Signal Stack: Company Intelligence & Executive Briefing Engine

You enter a company name and website. Signal Stack then:

1. **Researches** the company and labels each fact *verified* (with a quote checked against the source) or *assumed*.
2. **Interviews the founder** with 10 questions it writes one at a time from that research. It adds follow-ups when needed, lets the founder skip questions, and lets them edit answers later.
3. **Builds a Signal Stack** of competitors and sources. Every candidate is found through search, the founder's answers or model suggestions, fetched live, scored on how specific, credible and recent it is, and justified. This covers four categories: Customers, Competitors, Market and Internal.
4. **Monitors** the sources the founder approves. It respects robots.txt, removes duplicates, detects changed pages and keeps a history.
5. **Analyses** what changed. It keeps *facts* (backed by machine-verified quotes) separate from *interpretation*, and ranks signals with an explainable score.
6. **Writes the Monday Morning Brief.** Every claim cites stored evidence. Uncited items are removed automatically, and empty categories say "nothing meaningful happened".
7. **Runs on its own.** There is a weekly brief, a monthly source-health audit and context-change reassessment. Failed runs show up in the dashboard.

Everything uses **free or open-source tools**. See [docs/COST_STATEMENT.md](docs/COST_STATEMENT.md).

> **Docs:** [Technical documentation](docs/TECHNICAL.md) · [Demo runbook & video script](docs/DEMO_RUNBOOK.md) ·
> [Cost statement](docs/COST_STATEMENT.md) · [DB schema](schema.sql)

---

## Quick start (local, about 5 minutes)

Requires Python 3.11+.

```bash
git clone <your-repo-url> signal-stack && cd signal-stack
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # then add at least one free LLM key (below)
python -m signalstack doctor                             # tests every key/provider with a real request
python -m signalstack serve                              # http://127.0.0.1:5000
```

**Minimum configuration (`.env`):**

| Need | Free option | Variable |
|---|---|---|
| LLM (required) | Google AI Studio key → https://aistudio.google.com/apikey | `GEMINI_API_KEY` |
| LLM fallback | Groq key → https://console.groq.com/keys | `GROQ_API_KEY` |
| Fully local LLM | [Ollama](https://ollama.com) + `ollama pull llama3.1:8b`, set `LLM_PROVIDERS=ollama` | – |
| Web search for discovery | `ddgs` (installed, no key) **or** a self-hosted SearXNG (open source) | `USE_DDGS` / `SEARXNG_URL` / `SEARXNG_URL` |
| Reddit communities (optional) | Reddit "script" app; since Nov 2025 Reddit **manually approves** new API apps (Responsible Builder Policy), which can take days or be refused. Not needed: customer voice also comes from Stack Exchange, Hacker News, App Store reviews and forums | `REDDIT_CLIENT_ID/SECRET` |
| JavaScript-rendered sites (optional) | `pip install playwright && playwright install chromium` (open source) | `RENDER_JS=auto` |
| E-mail delivery (optional) | Gmail SMTP with an app password | `SMTP_*` |

Model IDs change often. If a call fails with "model not found", copy the current free Flash / Flash-Lite IDs from AI
Studio into `GEMINI_MODEL_SMART` / `GEMINI_MODEL_FAST`.

## Using it

1. **All companies → Company setup.** Enter the name and website. Research runs in the background and the page shows live progress.
2. **AI Interview.** Answer or skip each question. The "Why I'm asking" line shows which part of the research the question came from.
3. **Overview → Build Signal Stack.** Discovery finds competitors and sources, probes each one live and scores it.
4. **Source Manager.** Review the reasons, then click **Approve all recommended** or approve sources one at a time. You can add your own sources (they are checked and scored too) and add or remove competitors.
5. **Overview → Run now: crawl → analyse → brief.** The brief appears under **Monday Brief**, where you can export Markdown or e-mail-ready HTML, print to PDF and track actions.
6. **Internal Data.** Upload CSV, Excel, PDF or text files (CRM exports, call transcripts, feedback). The sample in `samples/internal/` is clearly marked as illustrative.
7. **Settings.** Set the briefing day and time, time zone, monitoring frequency and monthly audit day. **Trigger in 2 min** proves the scheduler works.
8. **Changing context.** Edit a profile fact or an interview answer, then click **Reassess Signal Stack** to get a report of what changed and why.

### Command line

```bash
python -m signalstack setup --name "MeetUniversity" --url https://www.meetuniversity.com   # interview in the terminal
python -m signalstack weekly --company all      # crawl → analyse → brief now
python -m signalstack monthly --company all     # source-health audit now
python -m signalstack tick                      # run whatever is due (for system cron)
python -m signalstack export --out samples      # write latest briefs + reports to samples/
python -m signalstack stats                     # counts vs. the assignment's minimum targets
python -m signalstack doctor                    # check API keys, search, news feeds, crawler
```

## Deployment

* **Docker (any VM, including the Oracle Cloud Always Free tier):** `docker build -t signal-stack . && docker run -p 8000:8000 --env-file .env -v $PWD/data:/data signal-stack`
* **Render / Railway / Fly free tiers:** use the Dockerfile. Free instances sleep and their disks are usually
  ephemeral. To handle the sleeping, set `CRON_SECRET` and enable `.github/workflows/scheduler.yml` (add repo secrets `APP_URL` and `CRON_SECRET`), which calls `POST /cron/tick` every hour. Mount a persistent disk where one is available, or the SQLite history resets on redeploy.
* Set `BASIC_AUTH_USER` and `BASIC_AUTH_PASSWORD` before exposing the dashboard publicly.
* Run **one** web worker (`gunicorn -w 1 --threads 8`). A file lock makes sure only one scheduler runs.

## Tests

```bash
pytest -q
```

25 tests run fully offline against a **fake web and a fake model, used only in tests**. They cover:

* Collection: robots.txt (including redirects to other hosts), the lookback window, near-duplicate linking, page-change detection, JS-rendered sites and sitemaps, and Stack Exchange.
* Evidence: quote verification and downgrading, original-publisher credibility for aggregated news, removal of uncited items from the brief, and rewriting or removing generic advice.
* Brief and analysis: empty-category wording, customer themes and internal uploads.
* Stack health: the monthly audit, relevance trends and the context-change reassessment.
* Operations: the scheduler (time zones, month ends, catch-up, failure visibility), recovery of runs interrupted by a restart, LLM provider fallback, lenient handling of model output, cross-site POST refusal, HTML sanitising and every dashboard page.

The application itself never uses fake data.

## Project layout

```
signalstack/
  config.py      env configuration            db.py         SQLite schema + helpers
  llm.py         free-tier LLM client (JSON, retries, fallback, cache, usage log)
  fetch.py       polite fetcher (robots.txt, per-host delays, size/time caps)
  search.py      web/news/HN/Reddit-API/App-Store discovery providers
  extract.py     HTML → text/date/links, RSS/Atom parsing, feed discovery
  research.py    initial research → verified/assumed profile
  interview.py   adaptive 10-question interview + follow-ups
  discovery.py   competitor + source discovery, live probing, justification, scoring
  crawler.py     monitoring, change detection, de-duplication, history
  analysis.py    triage → enrichment → analysis (facts vs interpretation) → customer themes
  ranking.py     explainable scoring; credibility / evidence / recency / novelty
  internal.py    CSV/Excel/PDF/text ingestion → objections, lost deals, requests, risks
  brief.py       Monday Morning Brief (citation-validated) + e-mail delivery
  audit.py       monthly Signal Stack audit + context-change reassessment
  scheduler.py   weekly brief / monthly audit / monitoring schedules, catch-up, cron tick
  pipeline.py    orchestration          web.py + templates/   dashboard       __main__.py   CLI
tests/           offline tests (fakes live here only)
docs/            technical doc, cost statement, demo runbook
samples/         generated sample reports + clearly-labelled sample internal data
```
