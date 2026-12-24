"""CLI entry point.

  python -m job_radar run [--dry-run] [--limit N]   daily radar pass
  python -m job_radar retire [--write-notion]       flag tracker rows whose posting has closed (no API cost)
  python -m job_radar check-boards                  verify company slugs (no API cost)
  python -m job_radar sweep [--write-notion]        Option D: batch cover notes for backlog
  python -m job_radar kits [--limit 40] [--write-notion]  application kits for top Radar matches
  python -m job_radar init-notion --parent <page>   create the tracker database in Notion
  python -m job_radar init-notion --check           verify the configured database has every column
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging

import requests
import yaml
from concurrent.futures import ThreadPoolExecutor

from .config import Settings, load_resume
from .cost import CostMeter
from .ingest import FETCHERS, fetch_all, hydrate_workday, keyword_prefilter, location_prefilter
from . import score as sc
from .profile import PROFILE

log = logging.getLogger("job_radar")

# Where the candidate will actually work (config/profile.yaml): remote in their country, or a named place.
IN_AREA = {"Remote-US", *PROFILE.in_area}
# Worldwide remote is fine, but only for the lanes the profile allows.
GLOBAL_OK_LANES = set(PROFILE.global_remote_ok_lanes)


def in_area(score: dict) -> bool:
    loc = score.get("location")
    return loc in IN_AREA or (loc == "Remote-Global" and score.get("lane") in GLOBAL_OK_LANES)


def _companies(settings: Settings) -> dict:
    """Boards + free filters. Filter lists in config/profile.yaml override the ones here, so a
    lane pack is a single file."""
    cfg = yaml.safe_load(settings.companies_path.read_text()) or {}
    for k in ("title_include", "title_exclude", "location_include"):
        if getattr(PROFILE, k) is not None:
            cfg[k] = getattr(PROFILE, k)
    return cfg


def cmd_init_notion(settings: Settings, parent: str | None, title: str, check: bool) -> None:
    from .notion_out import NotionTracker, check_database, create_database, page_id_from
    _clean_env()
    if check:
        if not settings.notion_database_id:
            raise SystemExit("No database configured. Set NOTION_DATABASE_ID or run init-notion --parent <page>.")
        missing = check_database(settings.notion_token, settings.notion_database_id)
        if missing:
            print("Missing or mistyped columns:")
            for m in missing:
                print(f"  - {m}")
            raise SystemExit(1)
        print(f"OK  database {settings.notion_database_id} has every column the radar writes.")
        return
    if not parent:
        raise SystemExit("Pass --parent <Notion page URL or id> (the page the tracker will live under), or --check.")
    db_id, url = create_database(settings.notion_token, page_id_from(parent), title)
    print(f"Created {title}: {url}")
    print("Add this to .env (local) and to your GitHub Actions secrets (cloud):")
    print(f"NOTION_DATABASE_ID={db_id}")


def cmd_check_boards(settings: Settings) -> None:
    cfg = _companies(settings)
    for ats, fetch in FETCHERS.items():
        for slug in cfg.get(ats) or []:
            n = len(fetch(slug))
            print(f"{'OK ' if n else 'ERR'} {ats:<10} {slug:<20} {n} postings")


def _clean_env() -> None:
    """Pasted secrets often carry stray whitespace or newlines; strip them."""
    import os
    for k in ("ANTHROPIC_API_KEY", "NOTION_TOKEN"):
        if os.getenv(k):
            os.environ[k] = os.environ[k].strip()


def load_seen(path, days: int, today: dt.date | None = None) -> dict:
    """external_id -> ISO date last scored. Entries older than `days` expire so reposts get a fresh look."""
    today = today or dt.date.today()
    try:
        raw = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    cutoff = today - dt.timedelta(days=days)
    return {k: v for k, v in raw.items() if dt.date.fromisoformat(v) >= cutoff}


def save_seen(path, seen: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(seen, sort_keys=True))


def drop_closed_finds(postings: list) -> list:
    """Search results can be months old, so check them before paying to score them. Postings that
    came straight from a company's live board a moment ago need no check."""
    from .liveness import CLOSED, LivenessChecker, text_closed
    live_feeds = {"Greenhouse", "Lever", "Ashby", "Workday"}
    found = [p for p in postings if p.source not in live_feeds]
    if not found:
        return postings
    checks = LivenessChecker().check_many([(p.external_id, p.url) for p in found])
    closed = {id(p) for p, c in zip(found, checks) if c.state == CLOSED or text_closed(p.description)}
    log.info("web finds: %d checked, %d already closed", len(found), len(closed))
    return [p for p in postings if id(p) not in closed]


def cmd_run(settings: Settings, dry_run: bool, limit: int | None) -> None:
    import anthropic
    _clean_env()
    from .notion_out import NotionTracker

    cfg = _companies(settings)
    resume = load_resume(settings)
    client = anthropic.Anthropic()
    meter = CostMeter(budget_usd=settings.max_run_usd)
    tracker = None if dry_run else NotionTracker(settings.notion_token, settings.notion_database_id)

    postings = fetch_all({k: cfg.get(k) for k in FETCHERS})
    pre = keyword_prefilter(postings, cfg.get("title_include", []), cfg.get("title_exclude", []))
    pre = location_prefilter(pre, cfg.get("location_include", []))
    if cfg.get("web_watch"):
        # Boards with no public API (CalCareers, county/city sites, career pages): found with
        # Claude + web search. They skip the title/location filters; the briefs already scope them.
        from .web_watch import fetch_web_watch
        web = fetch_web_watch(client, cfg["web_watch"], meter)
        postings += web
        # First in line: these searches are paid for, and at the back of the queue the cap cut them off.
        pre = web + pre
    seen = load_seen(settings.seen_path, settings.seen_days)
    before = len(pre)
    pre = [p for p in pre if p.external_id not in seen]
    log.info("skipping %d postings already scored in the last %d days", before - len(pre), settings.seen_days)
    if tracker:
        pre = [p for p in pre if not tracker.exists(p.external_id)]
    pre = drop_closed_finds(pre)
    today = dt.date.today().isoformat()
    cap = min(limit or settings.max_scored, settings.max_scored)
    log.info("fetched=%d prefiltered_new=%d cap=%d", len(postings), len(pre), cap)

    f_sys = sc.system_blocks(sc.load_prompt(settings.prompts_dir, "filter_rubric.md"), resume)
    s_sys = sc.system_blocks(sc.load_prompt(settings.prompts_dir, "scoring_rubric.md"), resume)

    def assess(p):
        """Filter then score one posting. Returns (posting, score|None, usages, error). Any API
        error is returned, not raised, so one bad call can't lose the rest of the chunk."""
        usages, model = [], settings.model_filter
        try:
            rel, u = sc.is_relevant(client, settings.model_filter, f_sys, p)
            usages += [(settings.model_filter, x) for x in u]
            if not rel["relevant"]:
                return p, None, usages, None
            model = settings.model_score
            s, u = sc.score(client, settings.model_score, s_sys, p)
            usages += [(settings.model_score, x) for x in u]
            return p, s, usages, None
        except Exception as e:
            usages += [(model, x) for x in getattr(e, "usages", [])]
            return p, None, usages, e

    results, scored, skipped, fatal = [], 0, 0, None
    workers = settings.workers
    # Descriptions cost one rate-limited request each, so fetch them only for what will be scored.
    queue = hydrate_workday(pre[:cap])
    for i in range(0, len(queue), workers * 4):
        if meter.over_budget:
            log.warning("budget $%.2f reached — stopping", settings.max_run_usd)
            break
        chunk = queue[i:i + workers * 4]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            outcomes = list(ex.map(assess, chunk))
        for p, s, usages, err in outcomes:
            for model, u in usages:
                meter.add(model, u)
            if err is not None:
                skipped += 1
                log.warning("skipped %s (%s): %s", p.external_id, p.title, err)
                continue
            seen[p.external_id] = today
            if s is None:
                continue
            scored += 1
            row = {"posting": p.to_dict(), "score": s, "notion_url": None}
            if tracker and in_area(s) and s["fit_score"] >= settings.fit_threshold:
                try:
                    row["notion_url"] = tracker.add(p, s)
                except requests.RequestException as e:   # one rejected row must not end the run
                    skipped += 1
                    seen.pop(p.external_id, None)        # not filed, so try it again next run
                    log.warning("could not file %s in Notion: %s", p.external_id, e)
            results.append(row)
        if not dry_run:  # save progress so a timeout or crash doesn't re-bill the same postings
            save_seen(settings.seen_path, seen)
        log.info("progress %d/%d scored=%d cost=$%.2f", min(i + len(chunk), len(queue)),
                 len(queue), scored, meter.spent)
        # Rejected key, no credit, outage: every call fails, so stop instead of working down the queue.
        if all(err is not None and not isinstance(err, (ValueError, KeyError, TypeError))
               for *_, err in outcomes):
            fatal = outcomes[-1][-1]
            break

    if not dry_run:
        save_seen(settings.seen_path, seen)
    _write_report(settings, results, meter, len(postings), len(pre))
    meter.log(settings.costs_path, "run-dry" if dry_run else "run")
    hits = sum(r["score"]["fit_score"] >= settings.fit_threshold and in_area(r["score"])
               for r in results)
    print(f"scored={scored} skipped={skipped} matches>={settings.fit_threshold}: {hits} cost=${meter.spent:.4f}")
    if fatal is not None:
        raise SystemExit(f"Stopped early: every model call in the last chunk failed ({type(fatal).__name__}: {fatal})")


def _write_report(settings, results, meter, fetched, prefiltered) -> None:
    settings.reports_dir.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    (settings.reports_dir / f"run_{stamp}.json").write_text(json.dumps(
        {"fetched": fetched, "prefiltered": prefiltered, "cost_usd": round(meter.spent, 4),
         "by_model": meter.by_model, "results": results}, indent=2, ensure_ascii=False))
    lines = [f"# Radar run {stamp}", "",
             f"Fetched {fetched} · new after title filter {prefiltered} · "
             f"scored {len(results)} · cost ${meter.spent:.4f}", "",
             "| Score | Fit | Company | Title | Lane |", "|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: -r["score"]["fit_score"]):
        s, p = r["score"], r["posting"]
        lines.append(f"| {s['fit_score']} | {s['fit']} | {p['company']} | "
                     f"[{p['title']}]({p['url']}) | {s['lane']} |")
    (settings.reports_dir / f"run_{stamp}.md").write_text("\n".join(lines) + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="job_radar")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="score but don't write to Notion")
    r.add_argument("--limit", type=int, default=None)
    sub.add_parser("check-boards")
    ini = sub.add_parser("init-notion", help="create (or verify) the Notion tracker database")
    ini.add_argument("--parent", default=None, help="Notion page URL or id the new database goes under")
    ini.add_argument("--title", default="Job Radar Tracker")
    ini.add_argument("--check", action="store_true", help="verify the configured database instead of creating one")
    rt = sub.add_parser("retire", help="flag Not Applied rows whose posting has closed (no model calls)")
    rt.add_argument("--limit", type=int, default=1500)
    rt.add_argument("--write-notion", action="store_true")
    k = sub.add_parser("kits")
    k.add_argument("--limit", type=int, default=40)
    k.add_argument("--min-score", type=int, default=50)
    k.add_argument("--model", default="claude-opus-5-5")
    k.add_argument("--judge", default="claude-opus-5-5")
    k.add_argument("--max-usd", type=float, default=30.0)
    k.add_argument("--write-notion", action="store_true")
    k.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default=None)
    k.add_argument("--revise", action="store_true", help="fix judge-flagged claims, then re-judge")
    k.add_argument("--redo", action="store_true", help="include rows that already have a kit")
    k.add_argument("--label", default="", help='e.g. "v2" to mark a regenerated kit')
    pp = sub.add_parser("prep")
    pp.add_argument("--limit", type=int, default=40)
    pp.add_argument("--min-score", type=int, default=50)
    pp.add_argument("--model", default="claude-opus-5-5")
    pp.add_argument("--judge", default="claude-opus-5-5")
    pp.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default="high")
    pp.add_argument("--max-usd", type=float, default=60.0)
    pp.add_argument("--write-notion", action="store_true")
    pp.add_argument("--no-revise", action="store_true")
    sw = sub.add_parser("sweep")
    sw.add_argument("--write-notion", action="store_true")
    sw.add_argument("--limit", type=int, default=150)
    sw.add_argument("--model", default="claude-opus-5-5")
    so = sub.add_parser("soq", help="SOQ drafts for CalCareers rows")
    so.add_argument("--limit", type=int, default=8)
    so.add_argument("--model", default="claude-opus-5-5")
    so.add_argument("--judge", default="claude-opus-5-5")
    so.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default="high")
    so.add_argument("--max-usd", type=float, default=8.0)
    so.add_argument("--write-notion", action="store_true")
    al = sub.add_parser("alerts", help="ticket + score every job in job-alert emails (and screen Upwork gigs)")
    al.add_argument("--days", type=int, default=2)
    al.add_argument("--max-usd", type=float, default=6.0)
    al.add_argument("--write-notion", action="store_true")
    fu = sub.add_parser("followups", help="detect employer replies; draft day-7 follow-ups into Notion")
    fu.add_argument("--max-send", type=int, default=5)
    fu.add_argument("--max-usd", type=float, default=3.0)
    mt = sub.add_parser("maintain", help="archive old run-log lines and coach notes on the lane-tuning page")
    mt.add_argument("--apply", action="store_true")
    mt.add_argument("--log-days", type=int, default=3)
    mt.add_argument("--keep-coach", type=int, default=2)
    a = ap.parse_args()
    settings = Settings()

    if a.cmd == "check-boards":
        cmd_check_boards(settings)
    elif a.cmd == "init-notion":
        cmd_init_notion(settings, a.parent, a.title, a.check)
    elif a.cmd == "run":
        cmd_run(settings, a.dry_run, a.limit)
    elif a.cmd == "retire":
        from .liveness import run_retire
        _clean_env()
        run_retire(settings, a.limit, a.write_notion)
    elif a.cmd == "kits":
        from .kits import run_kits
        run_kits(settings, a.limit, a.model, a.judge, a.min_score, a.max_usd, a.write_notion,
                 effort=a.effort, revise=a.revise, redo=a.redo, label=a.label)
    elif a.cmd == "prep":
        from .prep import run_prep
        run_prep(settings, a.limit, a.model, a.judge, a.min_score, a.effort, a.max_usd, a.write_notion,
                 revise=not a.no_revise)
    elif a.cmd == "soq":
        from .soq import run_soq
        _clean_env()
        run_soq(settings, a.limit, a.model, a.judge, a.effort, a.max_usd, a.write_notion)
    elif a.cmd == "alerts":
        from .inbox import run_alerts
        _clean_env()
        run_alerts(settings, a.days, a.max_usd, a.write_notion)
    elif a.cmd == "followups":
        from .inbox import run_followups
        _clean_env()
        run_followups(settings, a.max_send, a.max_usd)
    elif a.cmd == "maintain":
        from .maintenance import run_maintenance
        run_maintenance(settings.notion_token, PROFILE.notion_tuning_page, a.apply, a.log_days, a.keep_coach)
    elif a.cmd == "sweep":
        from .sweep import run_sweep
        run_sweep(settings, a.limit, a.model, a.write_notion)


if __name__ == "__main__":
    main()
