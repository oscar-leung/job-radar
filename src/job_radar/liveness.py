"""Is a posting still open? Closed ones are kept out of scoring and flagged in the tracker.

`check` answers open, closed or unknown. Closed needs positive evidence:
  * Greenhouse / Lever: the posting's API record is 404 while the company's board still answers
  * Ashby: the company's live board lists other jobs but not this one
  * Workday: the posting is 404 and the site's own search no longer finds its requisition id
  * CalCareers and other pages: 404/410, a "no longer accepting applications" notice, a passed
    final filing date, or a passed schema.org validThrough date
Timeouts, 403, 429, 5xx and anything ambiguous are unknown, and unknown never changes a row.
Job sites that need a login or forbid bots (LinkedIn, Indeed...) are not requested at all.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple
from urllib.parse import unquote, urlparse

import requests

from .ingest import UA, _wd_get, _wd_parts, _wd_post, strip_html

log = logging.getLogger(__name__)
TIMEOUT = 20
OPEN, CLOSED, UNKNOWN = "open", "closed", "unknown"
CLOSED_MARK = "CLOSED"   # Notes prefix on flagged rows

# Login walls or terms against automated access: never fetched, always unknown.
NO_FETCH = ("linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com", "upwork.com",
            "joinhandshake.com", "wellfound.com", "monster.com")


class Liveness(NamedTuple):
    state: str
    reason: str = ""


# ---------------------------------------------------------------- which board is it on?
_SRC = {"ashby": "ab", "lever": "lv", "greenhouse": "gh"}
_URL_REFS = [
    ("gh", re.compile(r"//(?:job-)?boards\.greenhouse\.io/([\w-]+)/jobs/(\d+)", re.I)),
    ("lv", re.compile(r"//jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", re.I)),
    ("ab", re.compile(r"//jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", re.I)),
]
_WD_URL = re.compile(r"//([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)(/job/[^?#]+)")


def ats_ref(external_id: str, url: str = "") -> tuple[str, str, str] | None:
    """(source, board, job id) from a radar External ID, or from the URL for hand-logged and
    alert rows, or None when the posting is not on a board with a public API."""
    parts = (external_id or "").split(":", 2)
    src = _SRC.get(parts[0], parts[0])
    if len(parts) == 3 and src in ("gh", "lv", "ab", "wd") and all(parts):
        return src, parts[1], parts[2]
    for src, rx in _URL_REFS:
        m = rx.search(url or "")
        if m:
            return src, unquote(m.group(1)), m.group(2)
    m = _WD_URL.search(url or "")
    if m:
        return "wd", "|".join(m.groups()[:3]), m.group(4)
    return None


# ---------------------------------------------------------------- reading a posting page
_GONE = re.compile(
    r"no longer (?:accepting|taking) (?:new )?applications"
    r"|(?:job|position|posting|role|requisition|opening|vacancy)(?: (?:posting|opening|listing|you(?: a|')re looking for))* "
    r"(?:is|has been) (?:no longer (?:available|open|active|posted)|filled|closed|expired|removed|cancell?ed)\b"
    r"|(?:job|position|posting) (?:has )?expired\b"
    r"|applications (?:are|have) (?:now )?(?:been )?closed\b", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|when|once|until|unless|after|before|whether|may|should|in case)\b[^.!?\n]*$", re.I)
_FILING = re.compile(r"final filing date\s*:?\s*(until filled|\d{1,2}/\d{1,2}/\d{4}|[a-z]{3,9}\.? \d{1,2},? \d{4})", re.I)
_VALID = re.compile(r'"validThrough"\s*:\s*"(\d{4}-\d{2}-\d{2})')


def _today() -> dt.date:
    """Filing deadlines are Pacific dates; the runner's clock is UTC. (UTC-8 all year: in summer a
    deadline passes an hour late, which only delays a flag.)"""
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=8)).date()


def _date(text: str) -> dt.date | None:
    text = text.replace(",", "").replace(".", "")
    for fmt in ("%m/%d/%Y", "%B %d %Y", "%b %d %Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def text_closed(text: str, today: dt.date | None = None) -> str:
    """Why this posting text says it is closed, or "" if it doesn't."""
    today = today or _today()
    for m in _GONE.finditer(text or ""):
        if not _CONDITIONAL.search(text[max(0, m.start() - 80):m.start()]):   # "if this job is closed, ..."
            return f'page says "{" ".join(m.group(0).split())[:80]}"'
    found = _FILING.findall(text or "")
    dates = [_date(f) for f in found]
    if dates and all(dates) and max(dates) < today:   # "Until Filled" parses to None: still open
        return f"final filing date {max(dates).isoformat()} has passed"
    return ""


def html_closed(html: str, today: dt.date | None = None) -> str:
    today = today or _today()
    valid = _VALID.findall(html or "")
    if valid and max(valid) < today.isoformat():
        return f"posting expired {max(valid)}"
    return text_closed(strip_html(re.sub(r"(?is)<(script|style).*?</\1>", "", html or "")), today)


# ---------------------------------------------------------------- the check
class LivenessChecker:
    """One per run: remembers board lookups, and stops asking a host that answers 429."""

    def __init__(self):
        self._lock = threading.Lock()
        self._board_locks: dict[tuple, threading.Lock] = {}
        self._boards: dict[tuple, object] = {}
        self._throttled: set[str] = set()

    def check(self, external_id: str, url: str = "") -> Liveness:
        """Never raises: any failure to find out is unknown."""
        try:
            ref = ats_ref(external_id, url)
            if ref:
                return {"gh": self._greenhouse, "lv": self._lever, "ab": self._ashby,
                        "wd": self._workday}[ref[0]](*ref[1:])
            if (external_id or "").startswith("alert:"):
                return Liveness(UNKNOWN, "tracking link from an alert email; not opened")
            return self._page(url)
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
            return Liveness(UNKNOWN, f"check failed: {type(e).__name__}")

    def check_many(self, items: list[tuple[str, str]], workers: int = 8) -> list[Liveness]:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(lambda it: self.check(*it), items))

    def _get(self, url: str) -> requests.Response:
        host = urlparse(url).netloc
        if host in self._throttled:
            raise requests.RequestException(f"{host} is rate limiting")
        r = requests.get(url, headers=UA, timeout=TIMEOUT)
        if r.status_code == 429:
            self._throttled.add(host)
        return r

    def _board(self, key: tuple, load):
        """load() once per board per run, even when several threads need it."""
        with self._lock:
            lock = self._board_locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self._boards:
                self._boards[key] = load()
            return self._boards[key]

    def _record(self, record_url: str, board_key: tuple, board_url: str) -> Liveness:
        """One API record per posting. A 404 counts only while the board itself still answers:
        a renamed or moved board would otherwise make every job there look closed."""
        code = self._get(record_url).status_code
        if code == 200:
            return Liveness(OPEN)
        if code != 404:
            return Liveness(UNKNOWN, f"HTTP {code}")
        if self._board(board_key, lambda: self._get(board_url).status_code) == 200:
            return Liveness(CLOSED, "removed from the company's job board")
        return Liveness(UNKNOWN, "company board not reachable")

    def _greenhouse(self, board: str, jid: str) -> Liveness:
        base = f"https://boards-api.greenhouse.io/v1/boards/{board}"
        return self._record(f"{base}/jobs/{jid}", ("gh", board), base)

    def _lever(self, org: str, jid: str) -> Liveness:
        base = f"https://api.lever.co/v0/postings/{org}"
        return self._record(f"{base}/{jid}", ("lv", org), f"{base}?mode=json&limit=1")

    def _ashby(self, org: str, jid: str) -> Liveness:
        def load():
            r = self._get(f"https://api.ashbyhq.com/posting-api/job-board/{org}")
            return {str(j["id"]).lower() for j in r.json()["jobs"]} if r.status_code == 200 else set()
        ids = self._board(("ab", org), load)
        if jid.lower() in ids:
            return Liveness(OPEN)
        if ids:
            return Liveness(CLOSED, "removed from the company's job board")
        return Liveness(UNKNOWN, "company board empty or not reachable")

    def _workday(self, spec: str, path: str) -> Liveness:
        t, w, site = _wd_parts(spec)
        base = f"https://{t}.{w}.myworkdayjobs.com/wday/cxs/{t}/{site}"
        if "workday" in self._throttled:   # every tenant shares one front door
            return Liveness(UNKNOWN, "Workday is rate limiting")
        r = _wd_get(base + path)
        if r.status_code == 429:
            self._throttled.add("workday")
        if r.status_code == 200:
            return Liveness(OPEN) if r.json().get("jobPostingInfo") else Liveness(UNKNOWN, "no posting in reply")
        if r.status_code != 404:
            return Liveness(UNKNOWN, f"HTTP {r.status_code}")
        # The path holds the title and city, so an edited posting can move. Look for its requisition id.
        req = re.sub(r"(\d{4,})-\d{1,2}$", r"\1", path.rsplit("_", 1)[-1]) if "_" in path else ""
        if not re.search(r"\d", req):
            return Liveness(UNKNOWN, "no requisition id to search for")
        s = _wd_post(f"{base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": req})
        if s.status_code != 200:
            return Liveness(UNKNOWN, f"site search HTTP {s.status_code}")
        if any(req in j.get("externalPath", "") for j in s.json()["jobPostings"]):
            return Liveness(OPEN, "moved to a new link")
        return Liveness(CLOSED, "removed from the company's job site")

    def _page(self, url: str) -> Liveness:
        u = urlparse(url or "")
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not host:
            return Liveness(UNKNOWN, "no link")
        if any(host == d or host.endswith("." + d) for d in NO_FETCH):
            return Liveness(UNKNOWN, "site does not allow automated checks")
        r = self._get(url)
        if r.status_code in (404, 410):
            return Liveness(CLOSED, f"link is dead (HTTP {r.status_code})")
        if r.status_code != 200:
            return Liveness(UNKNOWN, f"HTTP {r.status_code}")
        reason = html_closed(r.text)
        return Liveness(CLOSED, reason) if reason else Liveness(UNKNOWN, "page loads with no closing notice")


# ---------------------------------------------------------------- tracker rows
_FIT_RANK = {"🟢 Strong": 0, "🟡 Stretch": 1, "🎯 Reach": 2}


def row_ref(tracker, row: dict) -> tuple[str, str]:
    return tracker.text(row, "External ID"), (row["properties"].get("JD URL") or {}).get("url") or ""


def _score(notes: str) -> int:
    m = re.search(r"(\d+)/100", notes)
    return int(m.group(1)) if m else -1


def flag(tracker, row: dict, reason: str) -> bool:
    """Mark a row closed in Notion; a failed write is logged, not raised."""
    try:
        return tracker.mark_closed(row, reason)
    except requests.RequestException as e:
        log.warning("could not flag a closed row: %s", e)
        return False


def drop_closed(tracker, rows, checker: LivenessChecker, write: bool):
    """Yield rows whose posting is not known to be closed, flagging the closed ones on the way.
    Lazy, so a caller that stops at its limit makes no needless requests."""
    for r in rows:
        live = checker.check(*row_ref(tracker, r))
        if live.state != CLOSED:
            yield r
        elif write:
            flag(tracker, r, live.reason)


def run_retire(settings, limit: int, write_notion: bool) -> dict:
    """Re-check rows nobody has applied to yet, best matches first, and flag the closed ones."""
    from .notion_out import NotionTracker
    tracker = NotionTracker(settings.notion_token, settings.notion_database_id)
    rows = [r for r in tracker.open_rows() if tracker.select(r, "Fit") != "⚪ Skip"]
    rows.sort(key=lambda r: (_FIT_RANK.get(tracker.select(r, "Fit"), 3), -_score(tracker.text(r, "Notes"))))
    if len(rows) > limit:
        log.warning("%d rows to check, only the best %d checked (raise --limit)", len(rows), limit)
        rows = rows[:limit]
    checker = LivenessChecker()
    stats = {"checked": len(rows), OPEN: 0, CLOSED: 0, UNKNOWN: 0, "flagged": 0}
    unknown_why: Counter = Counter()
    lines = ["# Closed postings", "", "| Company | Title | Why |", "|---|---|---|"]
    for i in range(0, len(rows), 100):   # flag as we go, so a job timeout keeps what was found
        chunk = rows[i:i + 100]
        for r, live in zip(chunk, checker.check_many([row_ref(tracker, r) for r in chunk])):
            stats[live.state] += 1
            if live.state == UNKNOWN:
                unknown_why[live.reason] += 1
            if live.state != CLOSED:
                continue
            lines.append(f"| {tracker.text(r, 'Company')} | {tracker.text(r, 'Role / Title')} | {live.reason} |")
            if write_notion:
                stats["flagged"] += flag(tracker, r, live.reason)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    (settings.reports_dir / "retired.md").write_text("\n".join(lines) + "\n")
    # Counts only: Actions logs of a public repo are public.
    print(" ".join(f"{k}={v}" for k, v in stats.items()))
    for why, n in unknown_why.most_common(5):
        print(f"  unknown {n}: {why}")
    return stats
