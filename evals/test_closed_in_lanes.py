"""Closed postings are dropped before any model call, in every lane that spends on one."""
import sys
import types

import pytest
from test_liveness import R, _settings, notion, row, web  # noqa: F401  (fixtures)

from job_radar import __main__ as m
from job_radar import inbox, kits, prep, soq, sweep
from job_radar.ingest import Posting

GH = "https://boards-api.greenhouse.io/v1/boards/acme"
JD = {"content": "Build test suites. " * 40}


class Sent(Exception):
    """Raised instead of submitting a batch; carries the requests."""


@pytest.fixture
def lane(web, notion, monkeypatch, tmp_path):  # noqa: F811
    """Row 1 (best) is closed, rows 2 and 3 are open."""
    web.routes = {GH: R(200), f"{GH}/jobs/1": R(404), f"{GH}/jobs/2": R(200, JD), f"{GH}/jobs/3": R(200, JD)}
    notion.rows = [row(1, "gh:acme:1", "RADAR: 95/100"), row(2, "gh:acme:2", "RADAR: 90/100"),
                   row(3, "gh:acme:3", "RADAR: 85/100")]
    monkeypatch.setenv("RESUME_MD", "cv")

    def send(client, reqs, label):
        raise Sent([r["custom_id"] for r in reqs])
    batches = types.SimpleNamespace(create=lambda requests: send(None, requests, ""))
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(
        Anthropic=lambda: types.SimpleNamespace(messages=types.SimpleNamespace(batches=batches))))
    for mod in (kits, prep):
        monkeypatch.setattr(mod, "_run_batch", send)
    monkeypatch.setattr("job_radar.notion_out.NotionTracker.has_heading", lambda *a: False)
    return _settings(tmp_path)


def test_kits_skip_closed_and_still_fill_the_limit(lane, notion):  # noqa: F811
    with pytest.raises(Sent) as e:
        kits.run_kits(lane, 1, "m", "j", 50, 5, write_notion=True)
    assert e.value.args[0] == ["2"] and set(notion.patches) == {"1"}


def test_prep_skips_closed_and_still_fills_the_limit(lane, notion):  # noqa: F811
    with pytest.raises(Sent) as e:
        prep.run_prep(lane, 2, "m", "j", 50, "high", 5, write_notion=False)
    assert e.value.args[0] == ["2", "3"] and notion.patches == {}   # test runs write nothing


def test_sweep_skips_closed(lane):
    with pytest.raises(Sent) as e:
        sweep.run_sweep(lane, 150, "m", write_notion=False)
    assert e.value.args[0] == ["2", "3"]


def test_error_page_is_not_a_job_description(web):  # noqa: F811
    web.routes = {"https://co.com/job/1": R(404, "Page not found. " * 60)}
    assert kits.fetch_jd("web:x", "https://co.com/job/1") == ""


def test_soq_skips_a_passed_filing_date(lane, notion, monkeypatch):  # noqa: F811
    old, new = row(1, "cc:1"), row(2, "cc:2")
    for r in (old, new):
        r["properties"]["JD URL"]["url"] = f"https://calcareers.ca.gov/p?JobControlId={r['id']}"
    notion.rows = [old, new]
    monkeypatch.setattr(soq, "has_soq", lambda *a: False)
    monkeypatch.setattr(soq, "_run_batch", kits._run_batch)
    monkeypatch.setattr(soq, "fetch_posting", lambda url: (
        "Final Filing Date: " + ("12/1/2026 " if url.endswith("1") else "Until Filled ") + "duties " * 100, ""))
    with pytest.raises(Sent) as e:
        soq.run_soq(lane, 5, "m", "j", None, 5, write_notion=True)
    assert e.value.args[0] == ["2"] and set(notion.patches) == {"1"}


def _p(source, ext, url="", description=""):
    return Posting(source, "Acme", ext, "QA", "Remote", url, description)


def test_run_checks_search_finds_but_not_live_feeds(web):  # noqa: F811
    web.routes = {"https://a.co/1": R(404), "https://a.co/2": R(200, "Apply"), "https://a.co/3": R(500)}
    feed = _p("Greenhouse", "gh:acme:9")
    posts = [_p("Direct", "web:1", "https://a.co/1"), _p("Direct", "web:2", "https://a.co/2"),
             _p("CalCareers", "cc:3", "https://a.co/3", "Final filing date: 11/1/2026"), feed]
    assert [p.external_id for p in m.drop_closed_finds(posts)] == ["web:2", "gh:acme:9"]


def test_alerts_do_not_score_closed_jobs(web, lane, monkeypatch):  # noqa: F811
    monkeypatch.setattr(inbox, "_imap", lambda: types.SimpleNamespace(logout=lambda: None))
    monkeypatch.setattr(inbox, "fetch", lambda *a, **k: [{"from": "x@linkedin.com", "subject": "s", "body": "b"}])
    base = "https://boards.greenhouse.io/acme/jobs/"
    monkeypatch.setattr(inbox, "_ask", lambda *a, **k: {"jobs": [
        {"title": t, "company": "Acme", "url": base + str(i)} for i, t in ((1, "Gone"), (2, "Here"))]})
    scored = []

    def score(c, mo, sy, p):
        scored.append(p.title)
        raise ValueError("stop here")
    monkeypatch.setattr(inbox.sc, "score", score)
    stats = inbox.run_alerts(lane, 2, 5, write_notion=False)
    assert scored == ["Here"] and stats["closed"] == 1
