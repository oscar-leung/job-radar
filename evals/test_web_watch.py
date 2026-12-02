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
