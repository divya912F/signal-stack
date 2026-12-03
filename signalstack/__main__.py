"""Command line: python -m signalstack <command>

serve            run the dashboard (+ scheduler)            python -m signalstack serve --port 5000
tick             run due scheduled jobs once (system cron)  python -m signalstack tick
setup            full flow for a company from the terminal  python -m signalstack setup --name X --url https://x.com
weekly|monthly   run a pipeline now                         python -m signalstack weekly --company 1
export           write the latest brief(s) to a folder      python -m signalstack export --out samples
stats            evidence for the minimum targets           python -m signalstack stats
doctor           check API keys, search, news and crawler   python -m signalstack doctor
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import create_app, db, interview, pipeline, profile, scheduler


def _ids(arg: str) -> list[int]:
    if arg == "all":
        return [c["id"] for c in db.q("SELECT id FROM companies ORDER BY id")]
    return [int(x) for x in arg.split(",")]


def _print_result(run, res):
    print(f"run #{run.id}: {res.get('status')}  {json.dumps({k: v for k, v in res.items() if k != 'status'})}")
    log = db.q1("SELECT log FROM runs WHERE id=?", [run.id])["log"]
    print("\n".join("   " + ln for ln in log.splitlines()[-12:]))


def cmd_setup(a):
    cid = profile.create_company(a.name, a.url)
    scheduler.ensure_schedules(cid)
    print(f"Company #{cid} created")
    run, res = pipeline.start("research", cid, background=False)
    _print_result(run, res)
    answers = json.loads(Path(a.answers).read_text()) if a.answers else None
    i = 0
    while True:
        q = interview.next_question(cid)
        if not q:
            break
        print(f"\nQ{q['seq']} ({q['topic']}{', follow-up' if q['is_followup'] else ''}): {q['question']}\n   why: {q['rationale']}")
        if answers is not None:
            ans = answers[i] if i < len(answers) else ""
            i += 1
            print(f"A: {ans or '[skipped]'}")
        else:
            ans = input("A (blank = skip): ").strip()
        interview.answer(cid, q["id"], ans or None, skip=not ans)
    run, res = pipeline.start("discovery", cid, a.auto_approve, background=False)
    _print_result(run, res)
    if a.auto_approve:
        run, res = pipeline.start("weekly", cid, background=False)
        _print_result(run, res)
    print(f"\nOpen the dashboard to review company #{cid}.")


def cmd_run(a, kind):
    for cid in _ids(a.company):
        run, res = pipeline.start(kind, cid, trigger="manual", background=False)
        _print_result(run, res)


def cmd_export(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for c in db.q("SELECT * FROM companies ORDER BY id"):
        b = db.q1("SELECT * FROM briefs WHERE company_id=? ORDER BY id DESC LIMIT 1", [c["id"]])
        if not b:
            continue
        slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in c["name"]).strip("-")
        from .brief import to_html
        (out / f"{slug}-monday-brief.md").write_text(b["markdown"], encoding="utf-8")
        (out / f"{slug}-monday-brief.html").write_text(to_html(b["markdown"], b["title"]), encoding="utf-8")
        a_ = db.q1("SELECT * FROM audits WHERE company_id=? ORDER BY id DESC LIMIT 1", [c["id"]])
        if a_:
            (out / f"{slug}-{a_['kind']}-report.md").write_text(a_["markdown"], encoding="utf-8")
        print(f"wrote {slug}-monday-brief.md/.html")


def cmd_stats(_a):
    one = lambda sql, p=(): db.q1(sql, p)["n"]  # noqa: E731
    rows = []
    for c in db.q("SELECT * FROM companies ORDER BY id"):
        cid = c["id"]
        rows.append({
            "company": c["name"], "stage": c["stage"],
            "interview_questions": one("SELECT COUNT(*) n FROM interview_qa WHERE company_id=?", [cid]),
            "approved_sources": one("SELECT COUNT(*) n FROM sources WHERE company_id=? AND status='approved'", [cid]),
            "by_category": {r["category"]: r["n"] for r in db.q("SELECT category, COUNT(*) n FROM sources WHERE company_id=? AND status='approved' GROUP BY category", [cid])},
            "competitors": one("SELECT COUNT(*) n FROM competitors WHERE company_id=? AND status='approved'", [cid]),
            "records": one("SELECT COUNT(*) n FROM records WHERE company_id=?", [cid]),
            "external_records": one("SELECT COUNT(*) n FROM records WHERE company_id=? AND category!='internal'", [cid]),
            "signals": one("SELECT COUNT(*) n FROM signals WHERE company_id=?", [cid]),
            "briefs": one("SELECT COUNT(*) n FROM briefs WHERE company_id=?", [cid]),
            "audits": one("SELECT COUNT(*) n FROM audits WHERE company_id=?", [cid]),
            "runs_scheduled": one("SELECT COUNT(*) n FROM runs WHERE company_id=? AND trigger!='manual'", [cid]),
        })
    print(json.dumps(rows, indent=2))
    total = one("SELECT COUNT(*) n FROM records")
    external = one("SELECT COUNT(*) n FROM records WHERE category!='internal'")
    print(f"TOTAL collected records: {total} (external, crawled: {external})")


def cmd_doctor(_a) -> int:
    """Check every external dependency with a real request and print what to fix."""
    from . import fetch, llm, search
    from .config import settings
    ok_all = True

    def line(ok: bool, what: str, detail: str = "") -> None:
        nonlocal ok_all
        ok_all &= ok
        print(f"  {'OK  ' if ok else 'FAIL'}  {what}{' — ' + detail if detail else ''}")

    from . import __version__
    print(f"Signal Stack version {__version__}   (data folder: {settings.data_dir.resolve()})")
    for k in ("GEMINI_MODEL_SMART", "GEMINI_MODEL_FAST", "GROQ_MODEL_SMART", "GROQ_MODEL_FAST"):
        import os
        if os.getenv(k):
            print(f"  note: {k}={os.getenv(k)} is set in your environment/.env and overrides the built-in default")
    print("LLM providers (order: " + ", ".join(settings.llm_providers) + ")")
    provs = llm.available_providers()
    if not provs:
        line(False, "no provider configured", "set GEMINI_API_KEY and/or GROQ_API_KEY in .env")
    for name in provs:
        cfg = llm._provider_config(name) or {}
        for tier in ("smart", "fast"):
            try:
                out = llm.complete("doctor", "Reply with JSON only.", 'Return {"ok": true} as JSON.', tier=tier, only=[name])
                line('"ok"' in out.replace(" ", ""), f"{name} {tier} model {cfg.get(tier, '?')}", "responded")
            except Exception as e:
                line(False, f"{name} {tier} model {cfg.get(tier, '?')}", f"{str(e)[:220]} (check the model ID in AI Studio / console)")
    print("Web search (discovery)")
    wp = search.web_search_providers()
    if not wp:
        line(False, "no web search provider", "pip install ddgs (free, no key), or set SEARXNG_URL to a self-hosted SearXNG")
    else:
        res = search.web_search("OpenAI", 5)
        line(bool(res), f"{', '.join(wp)}", f"{len(res)} results for a test query")
    print("News feeds")
    prov, url = search.news_feed("technology", "US", 7)
    r = fetch.fetch(url, kind=search.fetch_kind_for(url))
    from .extract import parse_feed
    items = parse_feed(r.text) if r.ok else []
    line(bool(items), f"{prov} news search", f"{len(items)} items" if items else (r.error or "no items"))
    print("Community APIs")
    if search.reddit_enabled():
        line(bool(search.reddit_token()), "Reddit official API", "token obtained" if search.reddit_token() else "auth failed")
    else:
        print("  SKIP  Reddit API (optional) — set REDDIT_CLIENT_ID/SECRET for Reddit communities")
    r = fetch.fetch(search.hn_search_url("startup"), kind="api")
    line(r.ok, "Hacker News Algolia API", r.error or "reachable")
    r = fetch.fetch(search.stackexchange_url("travel", "visa"), kind="api")
    line(r.ok, "Stack Exchange API", r.error or "reachable")
    print("Crawler")
    r = fetch.fetch("https://www.example.com/")
    line(r.ok, "fetch + robots.txt check on example.com", r.error or f"HTTP {r.status}")
    print("Storage")
    line(settings.db_path.parent.exists(), f"database at {settings.db_path}")
    print("\nAll checks passed." if ok_all else "\nSome checks failed — fix the FAIL lines above (optional items can be skipped).")
    return 0 if ok_all else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="signalstack")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=5000)
    sub.add_parser("tick")
    s = sub.add_parser("setup"); s.add_argument("--name", required=True); s.add_argument("--url", required=True)
    s.add_argument("--answers", help="JSON list of interview answers (non-interactive); empty string = skip")
    s.add_argument("--auto-approve", action="store_true", help="approve recommended sources and run the first brief")
    for k in ("weekly", "monitor", "monthly", "brief", "reassess"):
        s = sub.add_parser(k); s.add_argument("--company", default="all")
    s = sub.add_parser("export"); s.add_argument("--out", default="samples")
    sub.add_parser("stats")
    sub.add_parser("doctor", help="test API keys, search, news, crawler")
    a = p.parse_args(argv)
    app = create_app(start_scheduler=(a.cmd == "serve"))
    if a.cmd == "serve":
        app.run(host=a.host, port=a.port, threaded=True, debug=False)
    elif a.cmd == "tick":
        print(scheduler.run_due(trigger="cron"))
    elif a.cmd == "setup":
        cmd_setup(a)
    elif a.cmd in ("weekly", "monitor", "brief", "reassess"):
        cmd_run(a, a.cmd)
    elif a.cmd == "monthly":
        cmd_run(a, "monthly_audit")
    elif a.cmd == "export":
        cmd_export(a)
    elif a.cmd == "stats":
        cmd_stats(a)
    elif a.cmd == "doctor":
        return cmd_doctor(a)


if __name__ == "__main__":
    sys.exit(main())
