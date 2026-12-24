"""Offline tests for the Notion writer: long text and dropped connections."""
import pytest
import requests

from job_radar import notion_out as no


def test_long_text_is_split_not_cut():
    text = "x" * 4500 + "follow-up 1 drafted"
    parts = no._rt(text)
    assert "".join(p["text"]["content"] for p in parts) == text
    assert all(len(p["text"]["content"]) <= 2000 for p in parts)
    assert no._rt("")[0]["text"]["content"] == ""


class _OK:
    status_code, headers = 200, {}

    def raise_for_status(self):
        pass


def test_reads_retry_after_a_dropped_connection(monkeypatch):
    calls = []

    def req(method, url, **k):
        calls.append(url)
        if len(calls) == 1:
            raise requests.ConnectionError("reset")
        return _OK()
    monkeypatch.setattr(no.requests, "request", req)
    monkeypatch.setattr(no.time, "sleep", lambda s: None)
    assert no._request("POST", "https://api.notion.com/v1/databases/x/query").status_code == 200
    assert len(calls) == 2


def test_page_create_is_not_repeated_after_a_timeout(monkeypatch):
    calls = []

    def req(method, url, **k):
        calls.append(url)
        raise requests.Timeout("read timed out")
    monkeypatch.setattr(no.requests, "request", req)
    with pytest.raises(requests.Timeout):
        no._request("POST", "https://api.notion.com/v1/pages")
    assert len(calls) == 1


def test_a_rejected_draft_does_not_stop_the_rest():
    t = no.NotionTracker("tok", "db")

    def bad(*a):
        raise requests.HTTPError("400")
    assert t.try_write(bad, "page") is False
    assert t.try_write(lambda *a: None, "page") is True
