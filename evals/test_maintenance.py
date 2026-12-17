import datetime as dt

from job_radar.maintenance import _plan


def _b(t, text, i):
    return {"id": str(i), "type": t, t: {"rich_text": [{"plain_text": text}]}, "has_children": False}


def test_plan_moves_old_log_lines_and_old_coach_sections():
    blocks = [
        _b("heading_2", "🎯 Coach Wed 12/16: what changed", 1), _b("bulleted_list_item", "a", 2),
        _b("heading_2", "🎯 Coach Tue 12/15", 3), _b("bulleted_list_item", "b", 4),
        _b("heading_2", "🎯 Coach Mon 12/14", 5), _b("bulleted_list_item", "c", 6),
        _b("heading_2", "🎯 Coach Sun 12/13", 7), _b("bulleted_list_item", "d", 8),
        _b("heading_2", "Apply · Greenhouse", 9), _b("bulleted_list_item", "keep me", 10),
        _b("heading_2", "Run log (lanes append one line each run)", 11),
        _b("bulleted_list_item", "2026-11-30 6:40 PM · old line", 12),
        _b("bulleted_list_item", "2026-12-15 6:40 PM · recent line", 13),
    ]
    moved = {b["id"] for b in _plan(blocks, dt.date(2026, 12, 16), log_days=7, keep_coach=3)}
    assert moved == {"7", "8", "12"}
