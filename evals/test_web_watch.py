from job_radar.web_watch import parse_postings, _external_id


def test_parse_postings_reads_json_array_in_prose():
    text = 'Here you go:\n[{"company":"DWR","title":"Information Technology Associate","location":"Sacramento",' \
           '"url":"https://calcareers.ca.gov/CalHrPublic/Jobs/JobPosting.aspx?JobControlId=512345","job_id":"JC-512345",' \
           '"description":"IT work"},{"title":"no url"}]'
    ps = parse_postings(text)
    assert len(ps) == 1
    assert ps[0].external_id == "cc:512345"
    assert ps[0].source == "CalCareers"


def test_parse_postings_bad_json_is_empty():
    assert parse_postings("no results") == []
    assert parse_postings("[not json]") == []


def test_external_id_stable_for_other_sites():
    a = _external_id("https://careers.vsp.com/job/1", "")
    assert a.startswith("web:") and a == _external_id("https://careers.vsp.com/job/1", "")


def test_workday_post_retries_on_429(monkeypatch):
    import job_radar.ingest as ing

    class R:
        def __init__(self, code):
            self.status_code, self.headers = code, {"Retry-After": "0"}
    calls = iter([R(429), R(429), R(200)])
    monkeypatch.setattr(ing.requests, "post", lambda *a, **k: next(calls))
    monkeypatch.setattr(ing.time, "sleep", lambda s: None)
    assert ing._wd_post("https://x", {}).status_code == 200


def test_workday_shards_cover_every_tenant_once():
    import datetime as dt
    from job_radar.ingest import workday_shard
    specs = [f"t{i}|wd1|Site" for i in range(60)]
    days = [workday_shard(specs, dt.date(2026, 12, d)) for d in (8, 9, 10)]
    assert sorted(sum(days, [])) == sorted(specs)


def test_parse_postings_survives_brackets_in_prose():
    text = 'Sources [1] and [2].\n[{"company":"SMUD","title":"QA Analyst","url":"https://smud.org/j/1"}]\nSee [1].'
    assert [p.title for p in parse_postings(text)] == ["QA Analyst"]
