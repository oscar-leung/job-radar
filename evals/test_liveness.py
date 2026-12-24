"""Offline tests for the closed-posting check. `web` answers every HTTP request from a table."""
import datetime as dt
import json

import pytest
import requests

from job_radar import ingest
from job_radar import liveness as lv
from job_radar import notion_out as no
from job_radar.config import Settings

TODAY = dt.date(2026, 12, 24)
UUID = "972635b6-713a-44cf-b82f-87a504bcdf3f"
GH = "https://boards-api.greenhouse.io/v1/boards/acme"
LV = "https://api.lever.co/v0/postings/acme"
AB = "https://api.ashbyhq.com/posting-api/job-board/acme"
WD = "https://t.wd1.myworkdayjobs.com/wday/cxs/t/S"


class R:
    def __init__(self, code, body=""):
        self.status_code, self.headers = code, {"Retry-After": "0"}
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def web(monkeypatch):
    """web.routes[url] = R(...) or an exception. Unlisted URLs fail the test. web.calls logs them."""
    class Web:
        routes, calls = {}, []
    Web.routes, Web.calls = {}, []

    def send(url, **k):
        Web.calls.append(url)
        got = Web.routes[url]
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(requests, "get", send)
    monkeypatch.setattr(requests, "post", send)
    monkeypatch.setattr(ingest.time, "sleep", lambda s: None)
    monkeypatch.setattr(lv, "_today", lambda: TODAY)
    return Web


def state(ext, url=""):
    return lv.LivenessChecker().check(ext, url).state


# --- Greenhouse and Lever -------------------------------------------------
@pytest.mark.parametrize("ext,base,board", [
    ("gh:acme:12", GH, GH), (f"lv:acme:{UUID}", LV, f"{LV}?mode=json&limit=1")])
def test_record_api(web, ext, base, board):
    record = f"{base}/jobs/12" if ext.startswith("gh") else f"{base}/{UUID}"
    web.routes = {record: R(200, "{}"), board: R(200, "[]")}
    assert state(ext) == "open"
    web.routes[record] = R(404)
    assert state(ext) == "closed"
    web.routes[board] = R(404)          # the whole board moved: says nothing about this job
    assert state(ext) == "unknown"
    web.routes[board] = R(503)
    assert state(ext) == "unknown"


@pytest.mark.parametrize("answer", [R(429), R(403), R(500), R(503), requests.Timeout("t"),
                                    requests.ConnectionError("c"), requests.exceptions.ProxyError("p")])
def test_failures_are_unknown_never_closed(web, answer):
    web.routes = {f"{GH}/jobs/12": answer, AB: answer, "https://co.com/job/1": answer}
    assert state("gh:acme:12") == "unknown"
    assert state(f"ab:acme:{UUID}") == "unknown"
    assert state("web:abc", "https://co.com/job/1") == "unknown"


def test_board_is_looked_up_once_and_a_throttling_host_is_left_alone(web):
    web.routes = {f"{GH}/jobs/{i}": R(404) for i in range(5)} | {GH: R(200)}
    got = lv.LivenessChecker().check_many([(f"gh:acme:{i}", "") for i in range(5)])
    assert {g.state for g in got} == {"closed"} and web.calls.count(GH) == 1
    web.calls.clear()
    web.routes = {f"{GH}/jobs/{i}": R(429) for i in range(5)}
    got = lv.LivenessChecker().check_many([(f"gh:acme:{i}", "") for i in range(5)], workers=1)
    assert {g.state for g in got} == {"unknown"} and len(web.calls) == 1


# --- Ashby ----------------------------------------------------------------
def test_ashby_uses_the_board_listing(web):
    web.routes = {AB: R(200, {"jobs": [{"id": UUID.upper()}]})}
    assert state(f"ab:acme:{UUID}") == "open"
    web.routes = {AB: R(200, {"jobs": [{"id": "other"}]})}
    assert state(f"ab:acme:{UUID}") == "closed"
    for reply in (R(200, {"jobs": []}), R(200, "<html>oops"), R(404)):
        web.routes = {AB: reply}
        assert state(f"ab:acme:{UUID}") == "unknown"


# --- Workday --------------------------------------------------------------
def test_workday(web):
    ext, path = "wd:t|wd1|S:/job/Davis/QA_R-12345-1", "/job/Davis/QA_R-12345-1"
    web.routes = {WD + path: R(200, {"jobPostingInfo": {"title": "QA"}})}
    assert state(ext) == "open"
    web.routes = {WD + path: R(404), f"{WD}/jobs": R(200, {"jobPostings": []})}
    assert state(ext) == "closed"
    web.routes[f"{WD}/jobs"] = R(200, {"jobPostings": [{"externalPath": "/job/Davis/Senior-QA_R-12345"}]})
    assert state(ext) == "open"            # retitled, same requisition
    web.routes[f"{WD}/jobs"] = R(422)
    assert state(ext) == "unknown"
    web.routes[WD + path] = R(403)
    assert state(ext) == "unknown"


def test_workday_throttle_stops_further_requests(web):
    web.routes = {f"{WD}/job/a_R-{i}": R(429) for i in range(3)}
    got = lv.LivenessChecker().check_many([(f"wd:t|wd1|S:/job/a_R-{i}", "") for i in range(3)], workers=1)
    assert {g.state for g in got} == {"unknown"} and len(set(web.calls)) == 1


# --- ids and links --------------------------------------------------------
@pytest.mark.parametrize("ext,url,ref", [
    ("gh:acme:12", "", ("gh", "acme", "12")),
    ("gh:12", "https://job-boards.greenhouse.io/acme/jobs/12?gh_src=x", ("gh", "acme", "12")),
    ("li:9", f"https://jobs.lever.co/acme/{UUID}/apply", ("lv", "acme", UUID)),
    ("ashby:" + UUID, f"https://jobs.ashbyhq.com/Acme%20Co/{UUID}", ("ab", "Acme Co", UUID)),
    ("", "https://t.wd1.myworkdayjobs.com/en-US/S/job/Davis/QA_R-1?x=1", ("wd", "t|wd1|S", "/job/Davis/QA_R-1")),
    ("cc:512345", "https://calcareers.ca.gov/x?JobControlId=512345", None),
])
def test_ats_ref(ext, url, ref):
    assert lv.ats_ref(ext, url) == ref


@pytest.mark.parametrize("ext,url", [
    ("li:1", "https://www.linkedin.com/jobs/view/1"), ("in:1", "https://indeed.com/viewjob?jk=1"),
    ("alert:abc", "https://click.example.com/t/token"), ("web:x", "file:///etc/passwd"), ("", "")])
def test_never_requested(web, ext, url):
    assert state(ext, url) == "unknown" and web.calls == []


# --- pages ----------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "This job is no longer accepting applications", "The position has been filled.",
    "Sorry, this job posting is no longer available", "The job you are looking for is no longer open",
    "This posting has expired", "Applications are now closed",
    "Final Filing Date: 12/23/2026", "Final Filing Date\nDecember 1, 2026"])
def test_closed_wording(text):
    assert lv.text_closed(text, TODAY)


@pytest.mark.parametrize("text", [
    "Final Filing Date: 12/24/2026", "Final Filing Date: Until Filled",
    "Final Filing Date: Until Filled. The first cut-off: Final Filing Date: 12/1/2026",
    "If this position is closed, please browse our other roles", "Open until the position has been filled",
    "This position supports a branch that is closed on Sundays", "Our last posting closed a Series B", ""])
def test_open_wording(text):
    assert lv.text_closed(text, TODAY) == ""


def test_page_status_and_expiry(web):
    u = "https://co.com/job/1"
    for reply, want in [(R(404), "closed"), (R(410), "closed"), (R(200, "<p>Apply now</p>"), "unknown"),
                        (R(200, '<script>{"validThrough": "2026-11-01T00:00"}</script>'), "closed"),
                        (R(200, '<script>{"validThrough": "2027-01-01"}</script>'), "unknown"),
                        (R(200, '<script>var s="This job is closed"</script>'), "unknown")]:
        web.routes = {u: reply}
        assert state("web:x", u) == want


# --- tracker --------------------------------------------------------------
def row(i, ext, notes="RADAR: 90/100", fit="🟢 Strong", status="Not Applied"):
    rt = lambda s: {"rich_text": [{"plain_text": s}]}
    return {"id": str(i), "properties": {
        "Company": {"title": [{"plain_text": "Acme"}]}, "Role / Title": rt("QA"), "External ID": rt(ext),
        "JD URL": {"url": None}, "Notes": rt(notes), "Fit": {"select": {"name": fit}},
        "Status": {"select": {"name": status}}}}


@pytest.fixture
def notion(monkeypatch):
    """notion.rows feeds every query; notion.patches collects page updates."""
    class N:
        rows, patches = [], {}
    N.rows, N.patches = [], {}

    def request(method, url, **k):
        if url.endswith("/query"):
            return R(200, {"results": N.rows})
        N.patches[url.rsplit("/", 1)[1]] = k["json"]["properties"]
        return R(200, "{}")
    monkeypatch.setattr(no.requests, "request", request)
    return N


def test_mark_closed_keeps_the_old_fit_and_notes(notion):
    t = no.NotionTracker("tok", "db")
    assert t.mark_closed(row(1, "gh:acme:1"), "removed")
    p = notion.patches["1"]
    notes = p["Notes"]["rich_text"][0]["text"]["content"]
    assert p["Fit"]["select"]["name"] == "⚪ Skip" and "Status" not in p
    assert notes.startswith("CLOSED ") and "Fit was 🟢 Strong" in notes and notes.endswith("RADAR: 90/100")
    assert not t.mark_closed(row(2, "gh:acme:1", status="Applied"), "removed")
    assert not t.mark_closed(row(3, "gh:acme:1", notes="CLOSED 2026-12-01: x"), "removed")
    assert set(notion.patches) == {"1"}


def _settings(tmp_path):
    s = Settings()
    for k, v in {"reports_dir": tmp_path, "notion_token": "tok", "notion_database_id": "db"}.items():
        object.__setattr__(s, k, v)
    return s


def test_retire_flags_closed_rows_only(web, notion, tmp_path, capsys):
    web.routes = {f"{GH}/jobs/1": R(404), f"{GH}/jobs/2": R(200), f"{GH}/jobs/3": R(500), GH: R(200)}
    notion.rows = [row(1, "gh:acme:1"), row(2, "gh:acme:2"), row(3, "gh:acme:3"),
                   row(4, "gh:acme:4", fit="⚪ Skip"), row(5, "gh:acme:5", notes="CLOSED 2026-12-01: x")]
    s = _settings(tmp_path)
    assert lv.run_retire(s, 100, write_notion=False)["closed"] == 1 and notion.patches == {}
    stats = lv.run_retire(s, 100, write_notion=True)
    assert stats == {"checked": 3, "open": 1, "closed": 1, "unknown": 1, "flagged": 1}
    assert set(notion.patches) == {"1"}
    assert "Acme" not in capsys.readouterr().out   # Actions logs are public


def test_retire_checks_the_best_rows_first(web, notion, tmp_path):
    web.routes = {f"{GH}/jobs/{i}": R(200) for i in (1, 2, 3)}
    notion.rows = [row(1, "gh:acme:1", fit="🎯 Reach"), row(2, "gh:acme:2", notes="RADAR: 80/100"),
                   row(3, "gh:acme:3", notes="ALERT RADAR: 95/100")]
    lv.run_retire(_settings(tmp_path), 1, write_notion=True)
    assert web.calls == [f"{GH}/jobs/3"]


def test_lanes_keep_rows_whose_state_is_unknown(web, notion):
    web.routes = {f"{GH}/jobs/1": R(404), f"{GH}/jobs/2": R(503), GH: R(200)}
    rows = [row(1, "gh:acme:1"), row(2, "gh:acme:2"), row(3, "li:3")]
    t = no.NotionTracker("tok", "db")
    assert [r["id"] for r in lv.drop_closed(t, rows, lv.LivenessChecker(), write=True)] == ["2", "3"]
    assert set(notion.patches) == {"1"}
