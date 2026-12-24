"""Gmail lanes that run on the API credit (GitHub Actions, IMAP/SMTP with a Gmail app password).

  alerts     Every job in every job-alert email (LinkedIn, Indeed, Glassdoor, ZipRecruiter,
             Dice, Simplify, Handshake, Wellfound, CalCareers...) gets a tracker row, scored for
             fit. Upwork job alerts get a gig pre-screen (fit, red flags, worth spending Connects?).
  followups  Part A: employer replies (interview, screen, assessment, rejection, offer) update
             tracker Status. Part B: drafts one polite day-7 follow-up to a real person, only after
             reading every thread with them (max 5 per run), and puts it on the tracker row for the
             candidate to send. This lane never sends email.

The run summary is posted as a Notion comment on the dashboard page so it reaches the
candidate's phone. Never emails the candidate. Never replies to scheduling requests.
"""
from __future__ import annotations

import datetime as dt
import email
import email.utils
import hashlib
import imaplib
import json
import logging
import os
import re
from email.header import decode_header, make_header

import requests

from . import score as sc
from .config import Settings, load_resume
from .cost import CostMeter
from .ingest import Posting, strip_html
from .liveness import CLOSED, LivenessChecker
from .profile import PROFILE

log = logging.getLogger(__name__)
FAST = "claude-haiku-5-5"
WRITER = "claude-opus-5-5"

ALERT_SENDERS = {
    "linkedin.com": "LinkedIn", "indeed.com": "Indeed", "glassdoor.com": "Glassdoor",
    "ziprecruiter.com": "ZipRecruiter", "dice.com": "Dice", "simplify.jobs": "Simplify",
    "joinhandshake.com": "Handshake", "wellfound.com": "Wellfound", "calcareers.ca.gov": "CalCareers",
    "edjoin.org": "EDJOIN", "builtin.com": "Built In", "monster.com": "Monster",
}
UPWORK = "upwork.com"


# ---------------------------------------------------------------- mail plumbing
def _creds() -> tuple[str, str]:
    user, pw = os.getenv("GMAIL_USER", "").strip(), os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not user or not pw:
        raise SystemExit("GMAIL_USER / GMAIL_APP_PASSWORD secrets are not set.")
    return user, pw


def _imap() -> imaplib.IMAP4_SSL:
    user, pw = _creds()
    m = imaplib.IMAP4_SSL("imap.gmail.com")
    m.login(user, pw)
    m.select('"[Gmail]/All Mail"', readonly=True)
    return m


def _h(v) -> str:
    return str(make_header(decode_header(v or "")))


def _body(msg) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    plain, html = "", ""
    for p in parts:
        ct = p.get_content_type()
        if p.get_content_disposition() == "attachment":
            continue
        try:
            text = p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if ct == "text/plain" and not plain:
            plain = text
        elif ct == "text/html" and not html:
            html = text
    if html:  # alert emails keep job links in the HTML; turn <a href> into "text (url)"
        html = re.sub(r'(?is)<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", html)
        html = strip_html(re.sub(r"(?is)<(script|style).*?</\1>", "", html))
    return (html or plain)[:30000]


def fetch(m, query: str, limit: int = 200) -> list[dict]:
    """Gmail search syntax via X-GM-RAW. Returns newest first."""
    # Send the query as an IMAP literal so quotes (e.g. "Company Name") and
    # non-ASCII characters can't break the command (Dec 17: BAD "Could not parse").
    m.literal = query.encode("utf-8")
    typ, data = m.search("UTF-8", "X-GM-RAW")
    ids = (data[0].split() if typ == "OK" and data and data[0] else [])[-limit:]
    out = []
    for i in reversed(ids):
        typ, d = m.fetch(i, "(RFC822 X-GM-THRID)")
        if typ != "OK" or not d or not isinstance(d[0], tuple):
            continue
        thrid = re.search(rb"X-GM-THRID (\d+)", d[0][0])
        msg = email.message_from_bytes(d[0][1])
        out.append({
            "thread": thrid.group(1).decode() if thrid else "",
            "msgid": msg.get("Message-ID", ""),
            "from": _h(msg.get("From")), "to": _h(msg.get("To")),
            "subject": _h(msg.get("Subject")), "date": msg.get("Date", ""),
            "body": _body(msg),
        })
    return out


def sender_domain(frm: str) -> str:
    addr = email.utils.parseaddr(frm)[1].lower()
    return addr.split("@")[-1] if "@" in addr else ""


def alert_source(frm: str) -> str | None:
    d = sender_domain(frm)
    if d.endswith(UPWORK):
        return "Upwork"
    for dom, name in ALERT_SENDERS.items():
        if d.endswith(dom):
            return name
    return None


_JOBID = [
    (re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)"), "li"),
    (re.compile(r"[?&]jk=([0-9a-f]{10,})"), "in"),
    (re.compile(r"glassdoor\.com/.*?jobListingId=(\d+)"), "gd"),
    (re.compile(r"upwork\.com/(?:jobs|freelance-jobs/apply)/[^\s?]*?(~[0-9a-z]+)"), "up"),
    (re.compile(r"JobControlId=(\d+)"), "cc"),
]


def alert_external_id(url: str) -> str:
    for rx, pre in _JOBID:
        m = rx.search(url or "")
        if m:
            return f"{pre}:{m.group(1)}"
    clean = re.sub(r"[?#].*$", "", url or "")
    return "alert:" + hashlib.sha1(clean.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- model helpers
def _ask(client, meter, model, system, user, tool, max_tokens=3000):
    r = client.messages.create(model=model, max_tokens=max_tokens, system=system,
                               output_config=sc.output_config(tool),
                               messages=[{"role": "user", "content": user}])
    meter.add(r.model or model, r.usage)
    return sc.parse_message(r, tool["name"])


EXTRACT_TOOL = {"name": "record_jobs", "description": "Every job listed in this alert email.",
                "input_schema": {"type": "object", "properties": {"jobs": {"type": "array", "items": {
                    "type": "object", "properties": {
                        "title": {"type": "string"}, "company": {"type": "string"},
                        "location": {"type": "string"}, "url": {"type": "string"},
                        "details": {"type": "string", "description": "pay, budget, type, snippet if shown"}},
                    "required": ["title", "company", "url"]}}}, "required": ["jobs"]}}

GIG_TOOL = {"name": "record_gig_screen", "description": "Pre-screen of one freelance gig post.",
            "input_schema": {"type": "object", "properties": {
                "fit_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "worth_connects": {"type": "boolean"},
                "red_flags": {"type": "array", "items": {"type": "string"}},
                "why": {"type": "string"}},
                "required": ["fit_score", "worth_connects", "red_flags", "why"]}}

GIG_SYSTEM = """You pre-screen freelance gig posts for ONE freelancer before they spend paid
Connects to bid. The resume below is their only background. Score fit 0-100 on whether they
can clearly do the work and win it. Red flags: asks to move off-platform or pay to start,
vague scope with a tiny budget, unverified payment with no hires, fake-review or
account-sharing requests, work outside the resume. worth_connects only if fit >= 60 and no
serious red flag. Be brief and plain."""


# ---------------------------------------------------------------- alerts lane
def run_alerts(settings: Settings, days: int, max_usd: float, write_notion: bool) -> dict:
    import anthropic
    from .notion_out import NotionTracker, _request, API, _rt

    resume = load_resume(settings)
    client, meter = anthropic.Anthropic(), CostMeter(budget_usd=max_usd)
    tracker = NotionTracker(settings.notion_token, settings.notion_database_id) if write_notion else None
    m = _imap()
    froms = " OR ".join(f"from:{d}" for d in [*ALERT_SENDERS, UPWORK])
    mails = [x for x in fetch(m, f"({froms}) newer_than:{days}d", limit=150) if alert_source(x["from"])]
    m.logout()
    log.info("alert emails: %d", len(mails))

    # Rows other lanes filed in the last 45 days, by company + title, so the same job isn't ticketed twice.
    known: set[tuple[str, str]] = set()
    if tracker:
        since = (dt.date.today() - dt.timedelta(days=45)).isoformat()
        for r in tracker._query_all({"timestamp": "created_time", "created_time": {"on_or_after": since}}):
            if tracker.text(r, "Notes").startswith("CLOSED"):
                continue   # a repost of a closed job is worth a fresh ticket
            known.add((tracker.text(r, "Company").lower().strip(), tracker.text(r, "Role / Title").lower().strip()))
    jobs: dict[str, tuple[Posting, str]] = {}
    for mail in mails:
        if meter.over_budget:
            break
        src = alert_source(mail["from"])
        try:
            out = _ask(client, meter, FAST, "Extract every job posting listed in this job-alert email. "
                       "Use the exact job link from the email. Skip ads, courses and 'see all jobs' links.",
                       f"Subject: {mail['subject']}\n\n{mail['body']}", EXTRACT_TOOL)
        except Exception as e:
            log.warning("extract failed for one %s email: %s", src, e)
            continue
        for j in out.get("jobs", []):
            ext = alert_external_id(j.get("url", ""))
            key = ((j.get("company") or "").lower().strip(), (j.get("title") or "").lower().strip())
            if ext in jobs or key in known or (tracker and tracker.exists(ext)):
                continue
            known.add(key)
            jobs[ext] = (Posting(source=src, company=j.get("company") or "Unknown", external_id=ext,
                                 title=j.get("title", ""), location=j.get("location", ""),
                                 url=j.get("url", ""), description=j.get("details", "")), mail["subject"])
    log.info("new alert jobs: %d", len(jobs))
    checks = LivenessChecker().check_many([(ext, p.url) for ext, (p, _) in jobs.items()])
    closed = [ext for ext, c in zip(list(jobs), checks) if c.state == CLOSED]
    for ext in closed:   # already gone: no scoring call, no ticket
        del jobs[ext]

    s_sys = sc.system_blocks(sc.load_prompt(settings.prompts_dir, "scoring_rubric.md"), resume)
    g_sys = [{"type": "text", "text": f"{GIG_SYSTEM}\n\n<resume>\n{resume}\n</resume>",
              "cache_control": {"type": "ephemeral"}}]
    today = dt.date.today().isoformat()
    stats = {"emails": len(mails), "jobs": len(jobs), "closed": len(closed), "tickets": 0, "strong": 0, "gigs_worth": 0}
    for ext, (p, subj) in jobs.items():
        if meter.over_budget:
            log.warning("budget reached; %d jobs left for next run", len(jobs) - stats["tickets"])
            break
        try:
            if p.source == "Upwork":
                g = _ask(client, meter, FAST, g_sys, f"{p.title}\n{p.description}\n{p.url}", GIG_TOOL, 800)
                stats["gigs_worth"] += bool(g["worth_connects"])
                fit = "🟢 Strong" if g["worth_connects"] and g["fit_score"] >= 75 else (
                    "🟡 Stretch" if g["worth_connects"] else "⚪ Skip")
                notes = (f"UPWORK SCREEN: {g['fit_score']}/100 ({today}). "
                         f"{'Worth Connects' if g['worth_connects'] else 'Skip'}. {g['why']}"
                         + (f" Red flags: {'; '.join(g['red_flags'])}." if g["red_flags"] else ""))
                props = {"Company": {"title": _rt(p.company)}, "Role / Title": {"rich_text": _rt(p.title)},
                         "JD URL": {"url": p.url or None}, "External ID": {"rich_text": _rt(ext)},
                         "Status": {"select": {"name": "Not Applied"}}, "Fit": {"select": {"name": fit}},
                         "Source Platform": {"select": {"name": "Upwork"}},
                         "Next Action": {"rich_text": _rt("Bid if worth Connects" if g["worth_connects"] else "Skip")},
                         "Notes": {"rich_text": _rt(notes)}}
            else:
                s, usages = sc.score(client, settings.model_score, s_sys, p)
                for u in usages:
                    meter.add(settings.model_score, u)
                stats["strong"] += s["fit"] == "🟢 Strong"
                from .notion_out import build_properties
                props = build_properties(p, s, today)
                notes = "".join(t["text"]["content"] for t in props["Notes"]["rich_text"])
                props["Notes"] = {"rich_text": _rt(f"ALERT {notes} From: {subj[:120]}")}
                props["Next Action"] = {"rich_text": _rt("From job alert: apply (every alert job gets a ticket)")}
        except Exception as e:
            for u in getattr(e, "usages", []):
                meter.add(settings.model_score, u)
            log.warning("score failed %s: %s", ext, e)
            continue
        if tracker:
            try:
                _request("POST", f"{API}/pages", headers=tracker.h,
                         json={"parent": {"database_id": tracker.db}, "properties": props})
            except requests.RequestException as e:   # one rejected row must not lose the rest
                log.warning("could not file %s in Notion: %s", ext, e)
                continue
            if tracker._ids is not None:
                tracker._ids.add(ext)
        stats["tickets"] += 1
    meter.log(settings.costs_path, "alerts")
    stats["cost"] = round(meter.spent, 2)
    print(json.dumps(stats))
    return stats


# ---------------------------------------------------------------- follow-ups lane
REPLY_TOOL = {"name": "record_reply", "description": "Classify one email.",
              "input_schema": {"type": "object", "properties": {
                  "is_employer_reply": {"type": "boolean"},
                  "kind": {"type": "string", "enum": ["interview", "screen", "assessment", "rejection",
                                                      "offer", "scheduling", "other"]},
                  "company": {"type": "string"}, "role": {"type": "string"},
                  "time_sensitive": {"type": "boolean"}, "summary": {"type": "string"}},
                  "required": ["is_employer_reply", "kind", "company", "role", "time_sensitive", "summary"]}}

FOLLOW_TOOL = {"name": "record_followup", "description": "Decide and draft one follow-up.",
               "input_schema": {"type": "object", "properties": {
                   "send": {"type": "boolean"}, "reason": {"type": "string"},
                   "subject": {"type": "string"}, "body": {"type": "string"}},
                   "required": ["send", "reason", "subject", "body"]}}

FOLLOW_SYSTEM = """You decide whether ONE polite follow-up email should go to a recruiter or
hiring manager about a job application, and draft it. You get every email thread with that
person and company, newest last. Do NOT send (send=false) if: anyone at the company already
replied after the application, the candidate already followed up, the person is not a real
human recruiter or hiring manager, the thread is about something else, or the role looks closed.
The note: 3-4 short sentences, plain and professional, names the exact role, one concrete fit
point from the resume below, one ask: is the role still open, and is there anything else to
share. No "Happy to set up a call". Never mention other applications or employers. Never
promise anything. Sign with "{{NAME}}". Use the resume as the only source of facts."""

STATUS_FOR = {"interview": "Interviewing", "screen": "Screening", "assessment": "Screening",
              "rejection": "Rejected", "offer": "Offer"}
_NOREPLY = re.compile(r"no-?reply|notifications?|mailer|careers@|jobs@|talent@|recruiting@|donotreply|ats\.|greenhouse|lever|ashby|workday|icims", re.I)


_STAGE = {"Screening": 1, "Interviewing": 2, "Offer": 3}
_FILLER = {"senior", "staff", "lead", "junior", "the", "and", "for", "of", "with", "remote", "engineer"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", text.lower()) if len(w) > 1} - _FILLER


def match_row(tracker, rows: list[dict], role: str) -> dict | None:
    """The tracker row an employer reply is about, or None when it isn't clear. A guess here can
    mark the wrong application Rejected, so several rows with no matching title change nothing."""
    if len(rows) == 1:
        return rows[0]
    want = _words(role)
    scored = [(len(want & _words(tracker.text(r, "Role / Title"))),
               tracker.select(r, "Status") not in ("", "Not Applied", "Drafting"), i) for i, r in enumerate(rows)]
    best = max(scored, key=lambda s: (s[0], s[1], -s[2]), default=(0, False, 0))
    return rows[best[2]] if best[0] else None


def advance(current: str, new: str) -> str:
    """Never move an application backwards (an assessment email mid-interviews is not Screening)."""
    return current if _STAGE.get(new, 9) < _STAGE.get(current, 0) else new


def _notion_comment(settings: Settings, text: str) -> None:
    """Post the run summary on the dashboard page so it reaches the candidate's phone."""
    from .notion_out import _request, API, _rt, _headers
    page = (os.getenv("NOTION_DASHBOARD_PAGE") or PROFILE.notion_dashboard_page).strip()
    if not page:
        return
    h = _headers(settings.notion_token)
    rich = []
    owner = (os.getenv("NOTION_OWNER_ID") or PROFILE.notion_owner_id).strip()
    if owner:
        rich.append({"type": "mention", "mention": {"user": {"id": owner}}})
        rich.append({"type": "text", "text": {"content": " "}})
    rich += _rt(text)
    try:
        _request("POST", f"{API}/comments", headers=h, json={"parent": {"page_id": page}, "rich_text": rich})
    except Exception as e:
        log.warning("Notion comment failed: %s", e)


def run_followups(settings: Settings, max_send: int, max_usd: float) -> dict:
    import anthropic
    from .notion_out import NotionTracker, _request, API, _rt

    resume = load_resume(settings)
    client, meter = anthropic.Anthropic(), CostMeter(budget_usd=max_usd)
    tracker = NotionTracker(settings.notion_token, settings.notion_database_id)
    m = _imap()
    stats = {"replies": 0, "updated": 0, "followups": 0, "urgent": []}  # followups = drafts ready

    # Part A: replies in the last 2 days (not alerts, not our own mail)
    user = _creds()[0].lower()
    for mail in fetch(m, "newer_than:2d -in:sent -category:promotions -category:social", limit=120):
        if alert_source(mail["from"]) or user in mail["from"].lower():
            continue
        if meter.over_budget:
            break
        try:
            c = _ask(client, meter, FAST, "Is this an employer or ATS email about the reader's own job "
                     "application (not a job alert, newsletter, marketing, receipt or login code)? Classify it.",
                     f"From: {mail['from']}\nSubject: {mail['subject']}\n\n{mail['body'][:6000]}", REPLY_TOOL, 600)
        except Exception as e:
            log.warning("classify failed: %s", e)
            continue
        if not c["is_employer_reply"]:
            continue
        stats["replies"] += 1
        if c["time_sensitive"] or c["kind"] in ("interview", "scheduling", "assessment", "offer"):
            stats["urgent"].append(f"{c['company']} · {c['role']}: {c['summary']}")
        status = STATUS_FOR.get(c["kind"])
        rows = tracker._query_all({"property": "Company", "title": {"contains": c["company"][:40]}}) if c["company"] else []
        r = match_row(tracker, rows, c["role"])
        if r and status:
            status = advance(tracker.select(r, "Status"), status)
            notes = tracker.text(r, "Notes")
            line = f"reply {dt.date.today().isoformat()}: {c['summary'][:200]}"
            if line[:40] not in notes:
                _request("PATCH", f"{API}/pages/{r['id']}", headers=tracker.h, json={"properties": {
                    "Status": {"select": {"name": status}},
                    "Notes": {"rich_text": _rt((notes + "\n" + line).strip())}}})
                stats["updated"] += 1

    # Part B: day-7 follow-ups (Applied 7-9 days ago, Strong, no follow-up yet)
    today = dt.date.today()
    if today.weekday() < 5:
        lo, hi = (today - dt.timedelta(days=9)).isoformat(), (today - dt.timedelta(days=7)).isoformat()
        try:
            cands = tracker._query_all({"and": [
                {"property": "Status", "select": {"equals": "Applied"}},
                {"property": "Fit", "select": {"equals": "🟢 Strong"}},
                {"property": "Date Applied", "date": {"on_or_after": lo}},
                {"property": "Date Applied", "date": {"on_or_before": hi}},
            ]})
        except Exception as e:
            log.warning("follow-up query failed: %s", e)
            cands = []
        f_sys = [{"type": "text", "text": f"{PROFILE.render(FOLLOW_SYSTEM)}\n\n<resume>\n{resume}\n</resume>",
                  "cache_control": {"type": "ephemeral"}}]
        for r in cands:
            if stats["followups"] >= max_send or meter.over_budget:
                break
            company, role = tracker.text(r, "Company"), tracker.text(r, "Role / Title")
            if "follow-up" in tracker.text(r, "Notes").lower():
                continue
            token = re.sub(r"[^a-z0-9]", "", company.lower())[:12]
            if len(token) < 3:
                continue
            threads = fetch(m, f'"{company}" newer_than:60d -from:({" OR ".join(ALERT_SENDERS)})', limit=40)
            people = {}
            for t in threads:
                for field in ("from", "to"):
                    name, addr = email.utils.parseaddr(t[field])
                    dom = addr.lower().split("@")[-1]
                    if addr and token[:5] in dom.replace("-", "") and not _NOREPLY.search(addr):
                        people.setdefault(addr.lower(), name)
            if not people:
                continue  # no real person known: the LinkedIn networking lane covers it
            addr = next(iter(people))
            history = fetch(m, f"from:{addr} OR to:{addr}", limit=30)
            hist_txt = "\n\n---\n\n".join(f"From: {h['from']}\nTo: {h['to']}\nDate: {h['date']}\n"
                                          f"Subject: {h['subject']}\n{h['body'][:3000]}" for h in reversed(history))
            try:
                f = _ask(client, meter, WRITER, f_sys, f"Company: {company}\nRole: {role}\nPerson: {people[addr]} <{addr}>"
                         f"\n\nAll threads with this person:\n{hist_txt[:40000]}", FOLLOW_TOOL, 1500)
            except Exception as e:
                log.warning("follow-up draft failed: %s", type(e).__name__)
                continue
            if not f["send"]:
                log.info("one candidate needs no follow-up")
                continue
            _request("PATCH", f"{API}/pages/{r['id']}", headers=tracker.h, json={"properties": {
                "Notes": {"rich_text": _rt((tracker.text(r, "Notes") + f"\nfollow-up 1 drafted {today} for {addr}").strip())},
                "Next Action": {"rich_text": _rt(f"Send follow-up below to {addr} (reply in their thread)")}}})
            tracker.append_blocks(r["id"], [f"## Follow-up draft {today} — review, then send yourself",
                                             f"To: {people[addr]} <{addr}>", f"Subject: {f['subject']}",
                                             *[p for p in f["body"].split("\n") if p.strip()]])
            stats["followups"] += 1
    m.logout()
    meter.log(settings.costs_path, "followups")
    stats["cost"] = round(meter.spent, 2)
    summary = (f"📬 replies {stats['replies']} (tracker updated {stats['updated']}) · follow-ups ready to send "
               f"{stats['followups']} · ${stats['cost']}" + "".join(f"\n⏰ {u}" for u in stats["urgent"][:8]))
    # Names and summaries go to Notion only: Actions logs of a public repo are public.
    print(json.dumps({**stats, "urgent": len(stats["urgent"])}))
    _notion_comment(settings, summary)
    return stats

