"""Offline tests for the daily run loop with fake model and Notion clients."""
import json
import sys
import types
from types import SimpleNamespace

import pytest
import requests

from job_radar import __main__ as m
from job_radar import notion_out as no
from job_radar import score as sc
from job_radar.cost import call_cost
from job_radar.ingest import Posting

SCORE = {"fit_score": 82, "fit": "🟡 Stretch", "lane": "QA/SDET", "location": "Remote-US",
         "resume_version": "QA-SDET", "reasons": [], "gaps": [], "bullets": ["a", "b", "c"]}


def post(i, source="Greenhouse", prefix="gh:x", **kw):
    return Posting(source, "x", f"{prefix}:{i}", "SDET", "Remote", f"https://x/{i}", kw.get("description", "d"))


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Returns run(posts, **settings) -> list of filed ids. Model calls pass and score 82."""
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=lambda: object()))
    monkeypatch.setattr(m, "load_resume", lambda s: "cv")
    monkeypatch.setattr(m, "_companies", lambda s: {"greenhouse": ["x"]})
    monkeypatch.setattr(m.sc, "is_relevant", lambda *a: ({"relevant": True}, [{}]))
    monkeypatch.setattr(m.sc, "score", lambda *a: (dict(SCORE), [{}]))
    filed = []

    class Tracker:
        reject = ()

        def __init__(self, *a): pass
        def exists(self, x): return False

        def add(self, p, s):
            if p.external_id in self.reject:
                raise requests.HTTPError("400 Bad Request")
            filed.append(p.external_id)
            return "url"
    monkeypatch.setattr(no, "NotionTracker", Tracker)

    def go(posts, **settings):
        monkeypatch.setattr(m, "fetch_all", lambda cfg: list(posts))
        s = m.Settings()
        for k, v in {"seen_path": tmp_path / "seen.json", "reports_dir": tmp_path, "workers": 2,
                     "costs_path": tmp_path / "c.csv", "max_scored": 100, "fit_threshold": 50, **settings}.items():
            object.__setattr__(s, k, v)
        m.cmd_run(s, dry_run=False, limit=None)
        return filed
    go.tracker, go.seen, go.filed = Tracker, tmp_path / "seen.json", filed
    return go


def test_one_api_error_skips_only_that_posting(run, monkeypatch):
    def score(c, mo, sy, p):
        if p.external_id == "gh:x:1":
            raise RuntimeError("529 overloaded")
        return dict(SCORE), [{}]
    monkeypatch.setattr(m.sc, "score", score)
    assert run([post(i) for i in range(4)]) == ["gh:x:0", "gh:x:2", "gh:x:3"]
    assert "gh:x:1" not in json.loads(run.seen.read_text())   # retried next run


def test_stops_when_every_call_fails(run, monkeypatch):
    calls = []

    def boom(*a):
        calls.append(1)
        raise RuntimeError("401 invalid x-api-key")
    monkeypatch.setattr(m.sc, "is_relevant", boom)
    with pytest.raises(SystemExit):
        run([post(i) for i in range(40)])
    assert len(calls) == 8   # one chunk (workers * 4), not all 40


def test_rejected_notion_row_does_not_end_the_run(run):
    run.tracker.reject = ("gh:x:0",)
    assert run([post(i) for i in range(3)]) == ["gh:x:1", "gh:x:2"]
    assert set(json.loads(run.seen.read_text())) == {"gh:x:1", "gh:x:2"}


def test_unusable_reply_still_reports_its_usage():
    class Client:
        class messages:
            @staticmethod
            def create(**kw):
                return SimpleNamespace(stop_reason="refusal", usage={"output_tokens": 7}, content=[])
    with pytest.raises(ValueError) as e:
        sc.score(Client, "claude-opus-5-5", [], post(1))
    assert e.value.usages == [{"output_tokens": 7}]


def test_cost_handles_dated_model_ids_and_search_fees():
    u = {"input_tokens": 1_000_000, "server_tool_use": {"web_search_requests": 8}}
    assert call_cost("claude-sonnet-5-5-20261001", u) == pytest.approx(2.08)


def test_descriptions_are_fetched_only_for_the_capped_queue(run, monkeypatch):
    asked = []
    monkeypatch.setattr("job_radar.ingest.workday_description", lambda ext: asked.append(ext) or "jd")
    run([post(i, "Workday", "wd:t|wd1|S", description="") for i in range(9)], max_scored=3)
    assert len(asked) == 3


def test_paid_web_watch_results_are_scored_before_the_cap(run, monkeypatch):
    monkeypatch.setattr(m, "_companies", lambda s: {"greenhouse": ["x"], "web_watch": [{"brief": "b"}]})
    monkeypatch.setattr("job_radar.web_watch.fetch_web_watch", lambda *a: [post(1, "CalCareers", "cc")])
    monkeypatch.setattr(m, "drop_closed_finds", lambda ps: ps)
    assert "cc:1" in run([post(i) for i in range(5)], max_scored=2)


def test_workday_description_retries_on_429(monkeypatch):
    from job_radar import ingest

    class R:
        def __init__(self, code): self.status_code, self.headers = code, {"Retry-After": "0"}
        def raise_for_status(self): pass
        def json(self): return {"jobPostingInfo": {"jobDescription": "Test releases"}}
    codes = iter([429, 200])
    monkeypatch.setattr(ingest.requests, "get", lambda *a, **k: R(next(codes)))
    monkeypatch.setattr(ingest.time, "sleep", lambda s: None)
    assert ingest.workday_description("wd:t|wd1|S:/job/x_R-1") == "Test releases"
