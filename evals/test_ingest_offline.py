"""Job-board fetchers against synthetic API responses (offline, no network)."""
import json
import socket
from pathlib import Path

import pytest
import requests

import job_radar.__main__ as m
from job_radar import config as cfg
from job_radar import ingest

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


class FakeResponse:
    def __init__(self, payload=None, status=200, headers=None, bad_json=False):
        self.payload, self.status_code, self.headers, self.bad_json = payload, status, headers or {}, bad_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        if self.bad_json:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self.payload


@pytest.fixture
def http(monkeypatch):
    """Replace requests.get / requests.post in the fetchers. `http.get` and `http.post` are
    lists of queued responses (or exceptions); `http.calls` records what was asked for."""
    class Http:
        get, post, calls = [], [], []

    def take(queue, method, url, **kw):
        Http.calls.append((method, url, kw.get("params") or kw.get("json")))
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    Http.get, Http.post, Http.calls = [], [], []
    monkeypatch.setattr(ingest.requests, "get", lambda url, **kw: take(Http.get, "GET", url, **kw))
    monkeypatch.setattr(ingest.requests, "post", lambda url, **kw: take(Http.post, "POST", url, **kw))
    monkeypatch.setattr(ingest.time, "sleep", lambda s: Http.calls.append(("SLEEP", s, None)))
    return Http


# --- the hermetic guard ------------------------------------------------------
def test_network_is_blocked_in_offline_tests(no_network):
    with pytest.raises(OSError, match="blocked"):
        socket.create_connection(("192.0.2.1", 443), timeout=1)
    with pytest.raises(OSError, match="blocked"):
        socket.socket().connect(("192.0.2.1", 443))
    assert len(no_network) == 2
    no_network.clear()          # this test meant to try; any other test that does fails at teardown


# --- Greenhouse / Lever / Ashby ---------------------------------------------
def test_greenhouse_maps_fields_and_strips_html(http):
    http.get = [FakeResponse(fixture("greenhouse_board.json"))]
    first, second = ingest.fetch_greenhouse("acme")
    assert http.calls == [("GET", "https://boards-api.greenhouse.io/v1/boards/acme/jobs", {"content": "true"})]
    assert (first.source, first.company, first.external_id) == ("Greenhouse", "acme", "gh:acme:101")
    assert (first.title, first.location, first.url) == ("Senior SDET", "Remote - US", "https://boards.example/acme/jobs/101")
    assert first.description.splitlines() == ["Build test frameworks.", "pytest", "Playwright"]
    assert (second.location, second.description) == ("", "")        # null location, no content


def test_lever_joins_lists_and_tolerates_null_location(http):
    http.get = [FakeResponse(fixture("lever_postings.json"))]
    first, second = ingest.fetch_lever("acme")
    assert http.calls[0][1:] == ("https://api.lever.co/v0/postings/acme", {"mode": "json"})
    assert (first.external_id, first.title, first.location) == ("lv:acme:aaaa-1111", "QA Engineer", "Sacramento, CA")
    assert first.description.splitlines() == ["Own release quality.", "What you will do", "Write API tests", "Triage bugs"]
    assert (second.location, second.description) == ("", "")


def test_ashby_falls_back_to_html_description_and_apply_url(http):
    http.get = [FakeResponse(fixture("ashby_board.json"))]
    first, second = ingest.fetch_ashby("acme")
    assert (first.external_id, first.url, first.description) == (
        "ab:acme:j-1", "https://ashby.example/acme/j-1", "Automate regression suites.")
    assert (second.location, second.url) == ("", "https://ashby.example/acme/j-2/apply")
    assert second.description.splitlines() == ["Measure model quality.", "Write evals."]


@pytest.mark.parametrize("fetch", [ingest.fetch_greenhouse, ingest.fetch_lever, ingest.fetch_ashby],
                         ids=["greenhouse", "lever", "ashby"])
@pytest.mark.parametrize("failure", [
    FakeResponse(status=404), FakeResponse(status=500), FakeResponse(bad_json=True), FakeResponse(payload=None),
    requests.Timeout("timed out"), requests.ConnectionError("dns"),
], ids=["404", "500", "bad-json", "null-body", "timeout", "connection-error"])
def test_a_failing_board_returns_no_postings_instead_of_raising(http, fetch, failure):
    http.get = [failure]
    assert fetch("acme") == []


def test_fetch_all_survives_one_broken_board_and_unknown_ats(monkeypatch):
    def boom(slug):
        raise KeyError("id")                        # e.g. a posting without an id
    monkeypatch.setitem(ingest.FETCHERS, "greenhouse", lambda slug: [slug + "-1", slug + "-2"])
    monkeypatch.setitem(ingest.FETCHERS, "lever", boom)
    got = ingest.fetch_all({"greenhouse": ["a", "b"], "lever": ["c"], "ashby": None, "madeup": ["x"]})
    assert sorted(got) == ["a-1", "a-2", "b-1", "b-2"]


# --- Workday -----------------------------------------------------------------
def test_workday_pages_until_a_short_page_and_dedupes_across_terms(http):
    page1, page2 = fixture("workday_search_page1.json"), fixture("workday_search_page2.json")
    http.post = [FakeResponse(page1), FakeResponse(page2), FakeResponse(page1), FakeResponse(page2)]
    got = ingest.fetch_workday("acme|wd5|Careers", terms=["quality", "test"])
    assert len(got) == 21                                        # 20 + 1, the posting with no path dropped
    assert [c[2]["offset"] for c in http.calls] == [0, 20, 0, 20]
    assert [c[2]["searchText"] for c in http.calls] == ["quality", "quality", "test", "test"]
    p = got[1]
    assert p.external_id == "wd:acme|wd5|Careers:/job/Remote/Quality-Engineer-1_R0001"
    assert p.url == "https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Quality-Engineer-1_R0001"
    assert (p.source, p.company, p.location, p.description) == ("Workday", "acme", "Remote, USA", "")
    assert got[-1].location == ""                                # null locationsText


def test_workday_backs_off_on_429_then_succeeds(http):
    http.post = [FakeResponse(status=429, headers={"Retry-After": "7"}), FakeResponse(status=429),
                 FakeResponse(fixture("workday_search_page2.json"))]
    got = ingest.fetch_workday("acme|wd5|Careers", terms=["quality"])
    assert len(got) == 1
    assert [c[1] for c in http.calls if c[0] == "SLEEP"] == [7.0, 3.0]   # Retry-After, then 2**1 * 1.5


def test_workday_gives_up_on_a_term_after_repeated_429(http):
    http.post = [FakeResponse(status=429)]
    assert ingest.fetch_workday("acme|wd5|Careers", terms=["quality"]) == []
    assert sum(c[0] == "POST" for c in http.calls) == 4


def test_workday_description_and_hydrate_drop_postings_without_one(http):
    http.get = [FakeResponse(fixture("workday_detail.json")), FakeResponse(status=404)]
    mk = lambda i, src="Workday", d="": ingest.Posting(src, "acme", f"wd:acme|wd5|Careers:/job/x_{i}", "t", "", "u", d)
    postings = [mk(1), mk(2), mk(3, src="Greenhouse", d="kept")]
    assert ingest.workday_description(postings[0].external_id).splitlines() == [
        "Validate medical device software.", "Python"]
    assert http.calls[0][1] == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/x_1"
    http.get = [FakeResponse(status=404)]
    assert [p.source for p in ingest.hydrate_workday(postings)] == ["Greenhouse"]


def test_workday_shards_cover_every_tenant_exactly_once(monkeypatch):
    import datetime as dt
    monkeypatch.setenv("RADAR_WORKDAY_SHARDS", "3")
    specs = [f"tenant{i}|wd5|Site" for i in range(30)]
    days = [ingest.workday_shard(specs, today=dt.date(2026, 1, 1) + dt.timedelta(days=d)) for d in range(3)]
    assert sorted(s for day in days for s in day) == sorted(specs)
    monkeypatch.setenv("RADAR_WORKDAY_SHARDS", "1")
    assert ingest.workday_shard(specs) == specs


# --- check-boards --------------------------------------------------------------
def test_check_boards_tells_a_failed_board_from_an_empty_one(http, monkeypatch, capsys, tmp_path):
    companies = tmp_path / "companies.yaml"
    companies.write_text("greenhouse: [live, empty, gone]\nlever: []\n")
    s = m.Settings()
    object.__setattr__(s, "companies_path", companies)
    monkeypatch.setattr(m, "FETCHERS", {"greenhouse": ingest.fetch_greenhouse})
    http.get = [FakeResponse(fixture("greenhouse_board.json")), FakeResponse({"jobs": []}), FakeResponse(status=404)]
    m.cmd_check_boards(s)
    out = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert [(line[0], line[2], line[3]) for line in out] == [("OK", "live", "2"), ("EMPTY", "empty", "0"), ("ERR", "gone", "0")]


# --- settings ------------------------------------------------------------------
def test_load_dotenv_reads_keys_skips_comments_and_never_overrides(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# a comment\n\nRADAR_T_ONE=first value\nRADAR_T_TWO = spaced   # trailing note\n"
                   "not a pair\nRADAR_T_SET=from-file\nRADAR_T_URL=https://e.example/?a=b\n")
    for k in ("RADAR_T_ONE", "RADAR_T_TWO", "RADAR_T_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RADAR_T_SET", "from-shell")
    cfg._load_dotenv(env)
    import os
    try:
        assert os.environ["RADAR_T_ONE"] == "first value"
        assert os.environ["RADAR_T_TWO"] == "spaced"
        assert os.environ["RADAR_T_URL"] == "https://e.example/?a=b"       # only the first = splits
        assert os.environ["RADAR_T_SET"] == "from-shell"                   # the shell wins
    finally:
        for k in ("RADAR_T_ONE", "RADAR_T_TWO", "RADAR_T_URL"):
            os.environ.pop(k, None)
    cfg._load_dotenv(tmp_path / "missing.env")                             # no file is fine


def test_load_resume_prefers_the_secret_then_the_file_then_stops(tmp_path, monkeypatch):
    s = cfg.Settings()
    path = tmp_path / "resume.md"
    object.__setattr__(s, "resume_path", path)
    monkeypatch.delenv("RESUME_MD", raising=False)
    with pytest.raises(SystemExit, match="No resume found"):
        cfg.load_resume(s)
    path.write_text("   \n")
    with pytest.raises(SystemExit):
        cfg.load_resume(s)
    path.write_text("# Sample Candidate\nQA engineer")
    assert cfg.load_resume(s).startswith("# Sample Candidate")
    monkeypatch.setenv("RESUME_MD", "from the secret")
    assert cfg.load_resume(s) == "from the secret"
