# Cost Statement

**Total running cost: $0.** Signal Stack uses only open-source software and genuinely free tiers. It needs no paid
API, no paid scraping platform and no paid AI service, and no credit card is required for any component in the
default configuration.

| Component | What is used | Cost | Free-tier limitations (verify current values; providers change them) |
|---|---|---|---|
| Language model (primary) | Google Gemini API free tier: `gemini-3.8-flash` (analysis), `gemini-3.5-flash-lite` (triage, extraction) | $0 | Limits are per Google Cloud project, with RPM, TPM and RPD caps shown in AI Studio. Daily quotas reset at midnight Pacific. Free-tier prompts may be used by Google to improve its products, so **do not upload confidential internal data while on the free tier**. Model IDs change. |
| Language model (fallback) | Groq free tier: `openai/gpt-oss-120b` (analysis), `openai/gpt-oss-20b` (triage, extraction) | $0 | Per-model free limits are shown on the Groq console's Limits page. Groq retires models periodically (Llama 3.3 70B / 3.1 8B were shut down on 16 Aug 2026), so model IDs are configurable in `.env`. |
| Language model (offline option) | Ollama + an open-weights model (e.g. Llama 3.1 8B) | $0 | Runs on your own hardware, with no rate limits or data sharing. Output quality is lower than hosted models. |
| Web search (discovery) | `ddgs` (open-source metasearch library, no key) **or** a self-hosted SearXNG (open source) | $0 | ddgs is unofficial and may be rate-limited by upstream engines; self-hosted SearXNG is the most robust free option. (Paid search APIs such as Brave — which no longer has a free plan — are deliberately not used.) |
| News monitoring | Google News RSS search feeds (used only if robots.txt allows) or the GDELT DOC 2.0 API (open, free) | $0 | Google News links go through a redirect. GDELT asks for about 1 request every 5 seconds, which the crawler enforces. |
| Communities & reviews | Stack Exchange API, Hacker News Algolia API, Apple App Store review RSS; Reddit official API only if credentials are granted | $0 | Reddit has required manual approval for new API apps since Nov 2025 and is optional; without it Reddit is skipped (reddit.com's robots.txt disallows crawling). Stack Exchange allows ~300 requests/day without a key. Review sites that disallow crawling are not crawled. |
| Crawling & parsing | requests, BeautifulSoup, lxml, trafilatura (optional), python-dateutil | $0 | Open source. robots.txt and per-host delays slow crawling on purpose. |
| App & storage | Flask, SQLite, pandas, openpyxl, pypdf, Markdown | $0 | Open source. SQLite with a single process is intended for one team. |
| Scheduling | Built-in scheduler thread; optional GitHub Actions cron (free minutes) calling `/cron/tick` | $0 | GitHub's scheduled workflows can be delayed during busy periods. |
| Hosting | Local machine, any free VM (e.g. an Always Free tier) via Docker, or a free PaaS tier | $0 | Free PaaS instances sleep (handled by the cron tick) and often have **ephemeral disks**, so mount persistent storage or history resets on redeploy. |
| E-mail delivery (optional) | Any SMTP account, e.g. Gmail with an app password | $0 | Provider sending limits apply. |

## How the system stays within free limits

* **Fewer LLM calls:** batching (20 records per triage call, 3 per analysis call, 10 sources per evaluation call), a
  keyword pre-sort before triage, and caps on deep analysis (`MAX_DEEP_ANALYSIS`, default 36) and triage
  (`MAX_TRIAGE_RECORDS`, default 300).
* **Pacing:** a minimum interval between calls to each provider (`LLM_MIN_INTERVAL_SECONDS`, default 6 s), back-off
  on HTTP 429, and automatic fallback to the next provider when a daily quota is used up.
* **No repeat spending:** a response cache means a re-run with the same inputs costs nothing.
* **Visible usage:** calls and failures per provider and day are logged and shown under Settings → LLM usage.
* **Gemini thinking level:** set to `low` by default (`GEMINI_THINKING_LEVEL`), which keeps token use and latency
  down.

## Approximate usage

* **Per new company setup:** about 40 smart-tier and 15 fast-tier calls (research, interview, discovery).
* **Per weekly brief:** about 15–20 smart and 3–5 fast calls.
* **Three companies:** about 200–250 calls in total. Free-tier daily quotas differ by model and project, and some
  have been cut sharply in the past, so check AI Studio. If your Gemini quota is smaller than this, configure Groq
  as a fallback (it is used automatically) or spread the three setups over two days. Cached responses are never paid
  for twice.
