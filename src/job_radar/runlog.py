"""One line per run in Notion, so every lane that runs on the API credit can be read there.

Each lane gets one row a month in the run-log database ("API lane · kits · Dec 2026"). A run adds
one line to that row's page and refreshes its last-run text, so a month of daily runs is one row,
not thirty. A failed run is logged too: a lane that stops shows up as a stale row.

It never breaks a lane: a missing setting is skipped and a Notion error is only a warning.
"""
from __future__ import annotations

import csv
import datetime as dt
import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .notion_out import API, _headers, _request, _rt
from .privacy import why

log = logging.getLogger(__name__)
LANES = {"run", "kits", "prep", "soq", "sweep", "alerts", "followups", "lane"}
ZONE = ZoneInfo("America/Los_Angeles")


def cost_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def run_url() -> str:
    repo, run = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_RUN_ID", "")
    return f"https://github.com/{repo}/actions/runs/{run}" if repo and run else ""


def outcome(ok: bool, rows: list[dict], minutes: float) -> str:
    """'✅ $1.23 · 40 calls · 6 min'. Spend is what CostMeter recorded; no record is not $0."""
    mark = "✅" if ok else "❌ failed"
    if not rows:
        return f"{mark} · spend not recorded · {minutes:.0f} min"
    usd = sum(float(r["usd"]) for r in rows)
    calls = sum(int(r["calls"]) for r in rows)
    return f"{mark} ${usd:.2f} · {calls} calls · {minutes:.0f} min"


def record(token: str, database_id: str, lane: str, text: str, now: dt.datetime, link: str = "") -> bool:
    """Add one line to this month's row for the lane, creating the row on the first run."""
    if not token or not database_id:
        return False
    h = _headers(token)
    title = f"API lane · {lane} · {now:%b %Y}"
    stamp = f"{now:%a %b} {now.day}, {now:%I:%M %p} PT"
    props = {"Date": {"date": {"start": now.date().isoformat()}},
             "Value/Outcome": {"rich_text": _rt(f"Last run {stamp}: {text}")}}
    if link:
        props["Link"] = {"url": link}
    line = {"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": _rt(f"{stamp} · {text}")}}
    try:
        found = _request("POST", f"{API}/databases/{database_id}/query", headers=h, json={
            "filter": {"property": "Name", "title": {"equals": title}}, "page_size": 1}).json()["results"]
        if found:
            page = found[0]["id"]
            _request("PATCH", f"{API}/blocks/{page}/children", headers=h, json={"children": [line]})
            _request("PATCH", f"{API}/pages/{page}", headers=h, json={"properties": props})
        else:
            _request("POST", f"{API}/pages", headers=h, json={
                "parent": {"database_id": database_id}, "children": [line],
                "properties": {"Name": {"title": _rt(title)},
                               "Category": {"select": {"name": "Scheduled task"}}, **props}})
    except Exception as e:  # the log must never fail the lane it describes
        log.warning("run log not written: %s", why(e))
        return False
    return True


def logged(lane: str, settings, database_id: str, work) -> None:
    """Run `work()`, then log how it went. Errors still reach the caller."""
    before, start, ok = len(cost_rows(settings.costs_path)), dt.datetime.now(ZONE), False
    try:
        work()
        ok = True
    finally:
        now = dt.datetime.now(ZONE)
        rows = cost_rows(settings.costs_path)[before:]
        record(settings.notion_token, database_id, lane,
               outcome(ok, rows, (now - start).total_seconds() / 60), now, run_url())
