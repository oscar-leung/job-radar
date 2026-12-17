"""Keep the lane-tuning Notion page small.

Every scheduled lane reads that page before it runs, so its size is paid again on every run.
This moves (copies, then removes) old material into an archive child page:
  * Run-log lines dated more than `log_days` ago
  * "🎯 Coach <day>" sections older than the newest `keep_coach` ones
Nothing is lost: everything moved is in "🗄 Lane tuning archive" under the same page, and
removed blocks also sit in Notion's trash. Dry run unless apply=True.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from .notion_out import API, _headers, _request

log = logging.getLogger(__name__)
ARCHIVE_TITLE = "🗄 Lane tuning archive"
_DATE = re.compile(r"(20\d\d)-(\d\d)-(\d\d)")
_TEXT_TYPES = ("paragraph", "bulleted_list_item", "numbered_list_item", "heading_1", "heading_2",
               "heading_3", "to_do", "toggle", "quote", "callout")


def _children(h, block_id: str) -> list[dict]:
    out, cursor = [], None
    while True:
        url = f"{API}/blocks/{block_id}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        d = _request("GET", url, headers=h).json()
        out += d.get("results", [])
        if not d.get("has_more"):
            return out
        cursor = d["next_cursor"]


def _plain(b: dict) -> str:
    t = b.get("type", "")
    return "".join(x.get("plain_text", "") for x in b.get(t, {}).get("rich_text", []))


def _copy(h, b: dict, depth: int = 0) -> dict | None:
    """A text block (with nested children, 2 levels) as a new block body."""
    t = b.get("type")
    if t not in _TEXT_TYPES:
        return {"type": "paragraph", "paragraph": {"rich_text": [
            {"type": "text", "text": {"content": f"[{t} block not copied]"}}]}}
    body = {k: v for k, v in b[t].items() if k in ("rich_text", "color", "checked", "icon")}
    rich = []
    for r in body.get("rich_text", []):   # re-emit as plain text runs with their links; drops mentions safely
        piece = {"type": "text", "text": {"content": r.get("plain_text", "")[:2000]},
                 "annotations": r.get("annotations", {})}
        if r.get("href"):
            piece["text"]["link"] = {"url": r["href"]}
        rich.append(piece)
    body["rich_text"] = rich
    if b.get("has_children") and depth < 2 and t not in ("heading_1", "heading_2", "heading_3"):
        kids = [_copy(h, c, depth + 1) for c in _children(h, b["id"])]
        body["children"] = [k for k in kids if k]
    return {"type": t, t: body}


def _plan(blocks: list[dict], today: dt.date, log_days: int, keep_coach: int) -> list[dict]:
    """Which top-level blocks to move."""
    move: list[dict] = []
    coach_sections: list[list[dict]] = []
    section: list[dict] | None = None
    in_log = False
    for b in blocks:
        if b["type"] == "heading_2":
            title = _plain(b)
            in_log = title.lower().startswith("run log")
            if title.startswith("🎯 Coach"):
                section = [b]
                coach_sections.append(section)
                continue
            section = None
            continue
        if section is not None:
            section.append(b)
            continue
        if in_log:
            m = _DATE.search(_plain(b)[:40])
            if m and (today - dt.date(*map(int, m.groups()))).days > log_days:
                move.append(b)
    for sec in coach_sections[keep_coach:]:   # newest coach sections come first on the page
        move += sec
    return move


def run_maintenance(token: str, page_id: str, apply: bool, log_days: int = 7, keep_coach: int = 3) -> dict:
    h = _headers(token)
    blocks = _children(h, page_id)
    move = _plan(blocks, dt.date.today(), log_days, keep_coach)
    chars = sum(len(_plain(b)) for b in move)
    stats = {"top_blocks": len(blocks), "to_move": len(move), "chars_moved_top_level": chars, "applied": apply}
    if not apply or not move:
        print(stats)
        return stats
    archive = next((b["id"] for b in blocks if b["type"] == "child_page"
                    and b["child_page"].get("title") == ARCHIVE_TITLE), None)
    if not archive:
        archive = _request("POST", f"{API}/pages", headers=h, json={
            "parent": {"page_id": page_id},
            "properties": {"title": {"title": [{"type": "text", "text": {"content": ARCHIVE_TITLE}}]}},
        }).json()["id"]
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    bodies = [{"type": "heading_2", "heading_2": {"rich_text": [
        {"type": "text", "text": {"content": f"Moved from Lane tuning on {stamp}"}}]}}]
    bodies += [c for c in (_copy(h, b) for b in move) if c]
    for i in range(0, len(bodies), 90):          # copy first ...
        _request("PATCH", f"{API}/blocks/{archive}/children", headers=h, json={"children": bodies[i:i + 90]})
    for b in move:                                # ... then remove (goes to Notion trash)
        _request("DELETE", f"{API}/blocks/{b['id']}", headers=h)
    stats["archive_page"] = archive
    print(stats)
    return stats
