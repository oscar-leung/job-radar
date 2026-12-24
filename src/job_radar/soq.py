"""Statement of Qualifications (SOQ) drafts for California state jobs (CalCareers).

For each CalCareers row in the tracker that is not applied yet and has no SOQ draft:
fetch the public posting and its duty statement PDF, read the SOQ instructions, and draft an
SOQ that answers each prompt using the duty statement's own wording plus resume facts only.
A judge checks every claim against the resume. Drafts go to the row's Notion page, marked
"verify before use". If the posting bans AI-written answers, the draft is labeled as
background material for the candidate to write the final answers from. Nothing is filed.
"""
from __future__ import annotations

import io
import json
import logging
import re

import requests

from . import score as sc
from .config import Settings, load_resume
from .cost import CostMeter
from .ingest import strip_html
from .liveness import flag, text_closed
from .kits import JUDGE_SCHEMA, JUDGE_SYSTEM, _max_tokens, _run_batch
from .profile import PROFILE

log = logging.getLogger(__name__)
UA = {"User-Agent": "Mozilla/5.0 (job-radar; personal job search)"}
HEADING = "SOQ draft"

SOQ_SYSTEM = """You write a Statement of Qualifications (SOQ) for ONE California state job
application. The candidate's resume is below. It is the only source of facts about them.

Hard rules:
1. Use ONLY experience, employers, tools, projects, numbers, exams and certifications that
   appear in the resume. Never invent metrics, titles, dates, tools or outcomes.
2. Never state years of experience. Say "extensive experience" if needed.
3. Follow the posting's SOQ instructions exactly: answer every numbered question in order,
   under its own heading, and respect any page or length limit (assume 2 pages, about 900
   words, if none is given).
4. Mirror the duty statement: reuse its key terms (the department's own words for the work,
   systems and values) where the resume honestly supports them. Name the department and
   its mission once, specifically.
5. Each answer: a direct first sentence, then 1-2 concrete examples from the resume
   (situation, what the candidate did, result), then how it applies to this position's duties.
6. Plain, professional, first person. No clichés, no flattery.
7. If a question asks about something the resume does not show, answer with the closest
   real experience and say so plainly; list it under gaps.

Fill the JSON fields:
- prompts: the SOQ questions as written in the posting (or a single general prompt if none).
- answers: one answer per prompt, same order.
- keywords_used: duty-statement terms you mirrored.
- gaps: requirements the resume does not clearly show, with how to address them.
- filing_notes: practical notes from the posting (final filing date, format, font or page
  limits, where to file, required exam list or eligibility, contact)."""

SOQ_SCHEMA = {
    "name": "record_soq",
    "description": "SOQ draft for this state job.",
    "input_schema": {
        "type": "object",
        "properties": {
            "prompts": {"type": "array", "items": {"type": "string"}},
            "answers": {"type": "array", "items": {"type": "string"}},
            "keywords_used": {"type": "array", "items": {"type": "string"}},
            "gaps": {"type": "array", "items": {"type": "string"}},
            "filing_notes": {"type": "array", "items": {"type": "string"}},
            "ai_use_prohibited": {"type": "boolean",
                                  "description": "true if the posting bans or discourages AI help, or asks for the applicant's own words"},
        },
        "required": ["prompts", "answers", "keywords_used", "gaps", "filing_notes", "ai_use_prohibited"],
    },
}

_AI_BAN = re.compile(r"(artificial intelligence|\bAI\b|chatgpt|generative)[^.]{0,160}"
                     r"(prohibit|refrain|not (be )?(used|permitted|allowed)|disqualif|must be (your|the applicant))"
                     r"|(refrain|avoid|do not use|don't use)[^.]{0,40}(\bAI\b|artificial intelligence|chatgpt|generative)"
                     r"|in your own words|own words",
                     re.I)
_DUTY = re.compile(r'href="([^"]+)"[^>]*>[^<]*duty statement', re.I)


LICENSED = re.compile(r"\b(attorney|counsel|nurse|physician|psychiatrist|pharmacist|dentist|"
                      r"veterinar|civil engineer|structural engineer|peace officer|correctional officer|"
                      r"firefighter|social worker|clinical psycholog)", re.I)


def ai_banned(text: str) -> bool:
    return bool(_AI_BAN.search(text or ""))


def _pdf_text(data: bytes, max_chars: int) -> str:
    try:
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)[:max_chars]
    except Exception as e:  # a bad PDF must not stop the run
        log.warning("duty statement PDF unreadable: %s", e)
        return ""


def fetch_posting(url: str, max_chars: int = 16000) -> tuple[str, str]:
    """Public CalCareers posting text + its duty statement text (if linked)."""
    try:
        r = requests.get(url, timeout=40, headers=UA)
        r.raise_for_status()
    except requests.RequestException as e:
        log.warning("posting fetch failed %s: %s", url, e)
        return "", ""
    html = r.text
    duty = ""
    m = _DUTY.search(html)
    if m:
        link = requests.compat.urljoin(url, m.group(1).replace("&amp;", "&"))
        try:
            d = requests.get(link, timeout=40, headers=UA)
            duty = (_pdf_text(d.content, max_chars) if d.content[:4] == b"%PDF"
                    else strip_html(d.text)[:max_chars])
        except requests.RequestException as e:
            log.warning("duty statement fetch failed %s: %s", link, e)
    text = strip_html(re.sub(r"(?is)<(script|style).*?</\1>", "", html))
    return text[:max_chars], duty


def soq_markdown(soq: dict, audit: dict | None, banned: bool) -> list[str]:
    out = [f"## {HEADING} — verify before use"]
    if banned:
        out.append("⚠️ This posting does not allow AI-written answers. Use this only as background "
                   "notes, and write the final SOQ in your own words.")
    if audit is None:
        out.append("Fabrication check: not run.")
    elif audit["verdict"] == "clean":
        out.append("Fabrication check: ✅ clean — every claim traced to the resume.")
    else:
        out.append(f"Fabrication check: ⚠️ {audit['verdict']} — fix these before using:")
        out += [f"- \"{u['quote']}\" — {u['why']}" for u in audit["unsupported"]]
    if soq.get("filing_notes"):
        out.append("### Filing notes")
        out += [f"- {n}" for n in soq["filing_notes"]]
    for i, (q, a) in enumerate(zip(soq["prompts"], soq["answers"]), 1):
        out.append(f"### {i}. {q[:180]}")
        out += [p for p in a.split("\n") if p.strip()]
    if soq.get("keywords_used"):
        out.append("### Duty-statement terms used")
        out.append(", ".join(soq["keywords_used"]))
    if soq.get("gaps"):
        out.append("### Gaps and how to address them")
        out += [f"- {g}" for g in soq["gaps"]]
    return out


def has_soq(tracker, page_id: str) -> bool:
    """True if the page already holds any SOQ (ours or one drafted by hand / another lane)."""
    from .notion_out import _request, API
    cursor = None
    while True:
        url = f"{API}/blocks/{page_id}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        data = _request("GET", url, headers=tracker.h).json()
        for b in data.get("results", []):
            t = b.get("type", "")
            if t.startswith("heading_") or t in ("paragraph", "toggle", "callout"):
                txt = "".join(x.get("plain_text", "") for x in b.get(t, {}).get("rich_text", []))
                if re.search(r"\bSOQ\b|statement of qualifications", txt, re.I):
                    return True
            if t == "child_page" and re.search(r"\bSOQ\b", b["child_page"].get("title", ""), re.I):
                return True
        if not data.get("has_more"):
            return False
        cursor = data["next_cursor"]


def run_soq(settings: Settings, limit: int, model: str, judge_model: str, effort: str | None,
            max_usd: float, write_notion: bool) -> None:
    import anthropic
    from .notion_out import NotionTracker

    resume = load_resume(settings)
    tracker = NotionTracker(settings.notion_token, settings.notion_database_id)
    rows = tracker._query_all({"and": [
        {"property": "Source Platform", "select": {"equals": "CalCareers"}},
        {"property": "Status", "select": {"equals": "Not Applied"}},   # Drafting = SOQ already in progress
        {"property": "JD URL", "url": {"contains": "calcareers.ca.gov"}},
        {"or": [{"property": "Fit", "select": {"is_empty": True}},
                {"property": "Fit", "select": {"does_not_equal": "⚪ Skip"}}]},
    ]})
    rows.sort(key=lambda r: r.get("created_time", ""), reverse=True)

    def sys_block(text):
        return [{"type": "text", "text": f"{text}\n\n<resume>\n{resume}\n</resume>",
                 "cache_control": {"type": "ephemeral"}}]

    reqs, meta = [], {}
    for r in rows:
        if len(reqs) >= limit:
            break
        if LICENSED.search(tracker.text(r, "Role / Title")):
            continue   # needs a license the candidate does not hold (bar, nursing, PE...)
        if has_soq(tracker, r["id"]):
            continue
        url = r["properties"]["JD URL"].get("url") or ""
        posting, duty = fetch_posting(url)
        if len(posting) < 500:
            log.warning("skip %s: posting not readable (closed or blocked?)", url)
            continue
        closed = text_closed(posting)   # filing date passed: nothing left to file
        if closed:
            log.info("skip %s: %s", url, closed)
            if write_notion:
                flag(tracker, r, closed)
            continue
        cid = r["id"].replace("-", "")
        company, role = tracker.text(r, "Company"), tracker.text(r, "Role / Title")
        meta[cid] = (r["id"], company, role, ai_banned(posting + duty))
        reqs.append({"custom_id": cid, "params": {
            "model": model, "max_tokens": _max_tokens(effort, 6000),
            "system": sys_block(PROFILE.render(SOQ_SYSTEM)),
            "output_config": sc.output_config(SOQ_SCHEMA, effort),
            "messages": [{"role": "user", "content":
                          f"Department: {company}\nPosition: {role}\n\n<posting>\n{posting}\n</posting>\n\n"
                          f"<duty_statement>\n{duty or '(not found; use the posting)'}\n</duty_statement>"}],
        }})
    if not reqs:
        print("No CalCareers rows need an SOQ.")
        return

    client = anthropic.Anthropic()
    meter = CostMeter(budget_usd=max_usd)

    def collect(results, model_, name, sink):
        for cid, res in results.items():
            if res.type != "succeeded":
                log.warning("%s: %s", cid, res.type)
                continue
            meter.add(model_, res.message.usage, batch=True)
            try:
                sink[cid] = sc.parse_message(res.message, name)
            except ValueError as e:
                log.warning("%s unparseable: %s", cid, e)

    soqs: dict = {}
    collect(_run_batch(client, reqs, "soq"), model, SOQ_SCHEMA["name"], soqs)
    audits: dict = {}
    if soqs and not meter.over_budget:
        jreqs = [{"custom_id": cid, "params": {
            "model": judge_model, "max_tokens": _max_tokens(effort, 2500), "system": sys_block(JUDGE_SYSTEM),
            "output_config": sc.output_config(JUDGE_SCHEMA, effort),
            "messages": [{"role": "user", "content": "Audit this SOQ:\n" + json.dumps(s, ensure_ascii=False)}],
        }} for cid, s in soqs.items()]
        collect(_run_batch(client, jreqs, "judge"), judge_model, JUDGE_SCHEMA["name"], audits)
        for a in audits.values():
            a["verdict"] = a.get("verdict") if a.get("verdict") in ("clean", "minor", "major") else "minor"

    out_dir = settings.reports_dir / "soq"
    out_dir.mkdir(parents=True, exist_ok=True)
    for cid, s in soqs.items():
        page_id, company, role, banned = meta[cid]
        banned = banned or bool(s.get("ai_use_prohibited"))
        lines = soq_markdown(s, audits.get(cid), banned)
        safe = re.sub(r"[^\w-]+", "_", f"{company}_{role}")[:80]
        (out_dir / f"{safe}.md").write_text(f"# {company} — {role}\n\n" + "\n\n".join(lines) + "\n")
        if write_notion:
            if tracker.try_write(tracker.append_blocks, page_id, lines):
                tracker.try_write(tracker.set_next_action, page_id, "Review SOQ draft below"
                                  + (" (write final answers yourself)" if banned else "")
                                  + ", then file on CalCareers")
    meter.log(settings.costs_path, "soq")
    print(f"soq={len(soqs)} audited={len(audits)} cost=${meter.spent:.4f}")
