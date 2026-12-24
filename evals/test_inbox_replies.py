"""Which tracker row an employer reply updates, and what reaches the (public) Actions log."""
import types

import pytest
from test_liveness import _settings, notion, row, web  # noqa: F401  (fixtures)

from job_radar import inbox
from job_radar.notion_out import NotionTracker


def _row(i, title, status="Applied"):
    r = row(i, f"gh:acme:{i}", status=status)
    r["properties"]["Role / Title"] = {"rich_text": [{"plain_text": title}]}
    return r


T = NotionTracker("tok", "db")


def test_match_row_needs_a_real_title_match():
    rows = [_row(1, "Senior Data Analyst"), _row(2, "QA Engineer"), _row(3, "Data Analyst, Risk", "Not Applied")]
    assert inbox.match_row(T, rows, "QA Automation Engineer")["id"] == "2"
    assert inbox.match_row(T, rows, "Data Analyst")["id"] == "1"        # applied beats never applied
    assert inbox.match_row(T, rows, "Senior Accountant") is None        # "Senior" alone is no match
    assert inbox.match_row(T, rows, "") is None
    assert inbox.match_row(T, rows[:1], "")["id"] == "1"
    assert inbox.match_row(T, [], "QA") is None


@pytest.mark.parametrize("now,new,want", [
    ("Applied", "Screening", "Screening"), ("Interviewing", "Screening", "Interviewing"),
    ("Offer", "Interviewing", "Offer"), ("Interviewing", "Rejected", "Rejected"), ("", "Offer", "Offer")])
def test_status_never_moves_backwards(now, new, want):
    assert inbox.advance(now, new) == want


def test_reply_details_stay_out_of_the_log(notion, web, monkeypatch, tmp_path, capsys, caplog):  # noqa: F811
    caplog.set_level("INFO")
    monkeypatch.setenv("RESUME_MD", "cv")
    monkeypatch.setenv("GMAIL_USER", "me@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
    monkeypatch.setitem(__import__("sys").modules, "anthropic", types.SimpleNamespace(Anthropic=lambda: None))
    monkeypatch.setattr(inbox, "_imap", lambda: types.SimpleNamespace(logout=lambda: None))
    monkeypatch.setattr(inbox, "fetch", lambda m, q, **k: [
        {"from": "hr@secretco.com", "subject": "s", "body": "b"}] if q.startswith("newer_than") else [])
    monkeypatch.setattr(inbox, "_ask", lambda *a, **k: {
        "is_employer_reply": True, "kind": "rejection", "company": "SecretCo", "role": "QA",
        "time_sensitive": True, "summary": "SecretCo said no"})
    posted = []
    monkeypatch.setattr(inbox, "_notion_comment", lambda s, text: posted.append(text))
    notion.rows = [_row(1, "QA Engineer")]
    inbox.run_followups(_settings(tmp_path), 5, 3)
    assert notion.patches["1"]["Status"]["select"]["name"] == "Rejected"
    assert "SecretCo" in posted[0]
    assert "SecretCo" not in capsys.readouterr().out + caplog.text
