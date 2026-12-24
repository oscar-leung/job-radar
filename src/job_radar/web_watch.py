"""Web watches: find postings that live outside the public ATS APIs (CalCareers, county and
city sites, career pages) with Claude's server-side web search tool.

Each watch in config/companies.yaml under `web_watch:` is a plain-language search brief.
Claude searches, then returns a JSON list of postings. They join the normal Radar pipeline
(seen cache, tracker dedupe, Opus scoring, Notion), so nothing is written without a score.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re

from .ingest import Posting

log = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"
SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 8}

PROMPT = """Find currently open job postings for this search brief:

{brief}

Search the web (official employer or government job sites first). Only include postings that
are open now, with a direct link to the posting. Return ONLY a JSON array, no prose, where each
item is:
{{"company": "...", "title": "...", "location": "...", "url": "...", "job_id": "JC number or
posting id if shown, else empty", "description": "2-6 sentences: duties, requirements, salary,
final filing date if shown"}}
Return [] if nothing matches. At most {limit} items."""

_JC = re.compile(r"JobControlId=(\d+)|JC-?(\d{6})", re.I)


def _external_id(url: str, job_id: str) -> str:
    m = _JC.search(url or "") or _JC.search(job_id or "")
    if m:
        return f"cc:{m.group(1) or m.group(2)}"
    return "web:" + hashlib.sha1((url or job_id).encode()).hexdigest()[:12]


def _source(url: str) -> str:
    return "CalCareers" if "calcareers" in (url or "").lower() else "Direct"


def _json_array(text: str) -> list:
    """The first JSON array of objects in the reply. Brackets in the prose around it, such as a
    "[1]" footnote, used to make the whole (paid) reply unreadable."""
    for m in re.finditer(r"\[", text):
        try:
            items, _ = json.JSONDecoder().raw_decode(text, m.start())
        except ValueError:
            continue
        if any(isinstance(it, dict) for it in items):
            return items
    return []


def parse_postings(text: str) -> list[Posting]:
    """Pull the JSON array out of the model's reply and turn it into Postings."""
    out = []
    for it in _json_array(text or ""):
        if not isinstance(it, dict) or not it.get("url") or not it.get("title"):
            continue
        out.append(Posting(
            source=_source(it["url"]),
            company=str(it.get("company") or "Unknown")[:200],
            external_id=_external_id(it["url"], str(it.get("job_id") or "")),
            title=str(it["title"])[:300],
            location=str(it.get("location") or ""),
            url=it["url"],
            description=str(it.get("description") or ""),
        ))
    return out


def fetch_web_watch(client, watches: list[dict], meter, limit: int = 15) -> list[Posting]:
    """Run each watch brief through Claude + web search. Cost goes on the run's CostMeter."""
    found: dict[str, Posting] = {}
    for w in watches or []:
        brief = w.get("brief") if isinstance(w, dict) else str(w)
        if not brief or meter.over_budget:
            continue
        try:
            resp = client.messages.create(
                model=w.get("model", MODEL) if isinstance(w, dict) else MODEL,
                max_tokens=4000,
                tools=[SEARCH_TOOL],
                messages=[{"role": "user", "content": PROMPT.format(brief=brief, limit=limit)}],
            )
        except Exception as e:  # one bad watch must not stop the daily run
            log.warning("web watch failed (%s): %s", brief[:60], e)
            continue
        meter.add(resp.model or MODEL, resp.usage)
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
        for p in parse_postings(text):
            found.setdefault(p.external_id, p)
        log.info("web watch '%s': %d postings", (w.get("name") if isinstance(w, dict) else brief)[:40], len(found))
    return list(found.values())
