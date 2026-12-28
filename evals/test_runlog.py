"""Run log and research lanes, offline: fake Notion, fake model."""
import datetime as dt
from types import SimpleNamespace as NS

import pytest

from job_radar import runlog, web_lanes
from job_radar.cost import CostMeter, call_cost

NOW = dt.datetime(2026, 12, 28, 7, 5, tzinfo=runlog.ZONE)


class Notion:
    """Records calls; `rows` is what a database query returns."""
    def __init__(self, rows=(), blocks=()):
        self.calls, self.rows, self.blocks = [], list(rows), list(blocks)

    def __call__(self, method, url, headers=None, json=None):
        self.calls.append((method, url.split("/v1/")[1], json))
        body = self.rows if url.endswith("/query") else self.blocks
        return NS(json=lambda: {"results": body})


def test_first_run_of_the_month_creates_the_row(monkeypatch):
    n = Notion()
    monkeypatch.setattr(runlog, "_request", n)
    assert runlog.record("ntn_x", "db", "kits", "✅ $1.00", NOW, "https://x/run")
    _, path, body = n.calls[-1]
    assert path == "pages" and body["properties"]["Name"]["title"][0]["text"]["content"] == "API lane · kits · Dec 2026"
    assert body["properties"]["Link"] == {"url": "https://x/run"} and len(body["children"]) == 1


def test_later_runs_add_a_line_to_the_same_row(monkeypatch):
    n = Notion(rows=[{"id": "p1"}])
    monkeypatch.setattr(runlog, "_request", n)
    assert runlog.record("ntn_x", "db", "kits", "✅ $1.00", NOW)
    assert [c[:2] for c in n.calls[1:]] == [("PATCH", "blocks/p1/children"), ("PATCH", "pages/p1")]


def test_a_notion_error_or_missing_setting_never_breaks_the_lane(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no access")
    monkeypatch.setattr(runlog, "_request", boom)
    assert runlog.record("ntn_x", "db", "kits", "x", NOW) is False
    assert runlog.record("", "db", "kits", "x", NOW) is False
    assert runlog.record("ntn_x", "", "kits", "x", NOW) is False


@pytest.mark.parametrize("fails", [False, True])
def test_spend_is_this_run_only_and_failures_are_logged_and_raised(monkeypatch, tmp_path, fails):
    s, seen = NS(costs_path=tmp_path / "costs.csv", notion_token="ntn_x"), []
    monkeypatch.setattr(runlog, "record", lambda *a, **k: seen.append(a))

    def spend(usd):
        m = CostMeter(budget_usd=9, spent=usd, calls=2)
        m.log(s.costs_path, "x")
    spend(5.0)   # an earlier step of the same workflow

    def work():
        spend(1.25)
        if fails:
            raise SystemExit(1)
    if fails:
        with pytest.raises(SystemExit):
            runlog.logged("soq", s, "db", work)
    else:
        runlog.logged("soq", s, "db", work)
    text = seen[0][3]
    assert "$1.25 · 2 calls" in text and text.startswith("❌" if fails else "✅")


def test_no_cost_record_is_not_reported_as_zero():
    assert "not recorded" in runlog.outcome(True, [], 3) and "$" not in runlog.outcome(True, [], 3)


def test_web_searches_are_part_of_the_cost():
    assert call_cost("claude-sonnet-5-5", {"server_tool_use": {"web_search_requests": 8}}) == pytest.approx(0.08)
    assert call_cost("claude-sonnet-5-5", NS(input_tokens=0, server_tool_use=None)) == 0


def test_findings_need_every_field_and_a_link():
    text = ("Here you go:\n- Acme | rating | $20/hr | US | https://a.example | tax form\n"
            "Bad | no link | ? | US | n/a | x\nB | r | ? | US | https://b.example | y")
    assert web_lanes.parse_lines(text, 10) == ["Acme · rating · $20/hr · US · https://a.example · tax form",
                                               "B · r · ? · US · https://b.example · y"]
    assert len(web_lanes.parse_lines(text, 1)) == 1


def _lane(monkeypatch, tmp_path, replies):
    import anthropic
    n = Notion(rows=[{"id": "old"}], blocks=[{"type": "bulleted_list_item", "bulleted_list_item": {
        "rich_text": [{"plain_text": "Oldco · rating"}]}}])
    asked, queue = [], list(replies)

    def create(**kw):
        asked.append(kw)
        text, stop = queue.pop(0)
        return NS(model="claude-sonnet-5-5", usage={"input_tokens": 1000}, stop_reason=stop,
                  content=[NS(type="text", text=text)])
    monkeypatch.setattr(anthropic, "Anthropic", lambda: NS(messages=NS(create=create)))
    monkeypatch.setattr(web_lanes, "_request", n)
    s = NS(costs_path=tmp_path / "costs.csv", notion_token="ntn_x")
    go = lambda: web_lanes.run_web_lane(s, [{"name": "scout", "title": "Scout", "brief": "Find things"}], "scout", "db", 1)
    return n, asked, go


def test_a_lane_skips_known_names_resumes_a_pause_and_saves_one_page(monkeypatch, tmp_path):
    n, asked, go = _lane(monkeypatch, tmp_path, [
        ("", "pause_turn"), ("New | rating | ? | US | https://n.example | pay", "end_turn")])
    assert go() == 1 and len(asked) == 2
    assert "Oldco" in asked[0]["messages"][0]["content"]
    assert [c[1] for c in n.calls].count("pages") == 1


def test_an_empty_week_saves_nothing_and_a_garbled_reply_fails(monkeypatch, tmp_path):
    n, _, go = _lane(monkeypatch, tmp_path, [("NOTHING NEW", "end_turn")])
    assert go() == 0 and "pages" not in [c[1] for c in n.calls]
    _, _, go = _lane(monkeypatch, tmp_path, [("Sorry, I could not search.", "end_turn")])
    with pytest.raises(RuntimeError):
        go()
