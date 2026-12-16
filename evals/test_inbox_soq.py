from email.message import EmailMessage

from job_radar import inbox, soq


def test_alert_ids_are_stable_per_site():
    assert inbox.alert_external_id("https://www.linkedin.com/comm/jobs/view/4123/?trk=x") == "li:4123"
    assert inbox.alert_external_id("https://www.indeed.com/rc/clk?jk=0123456789abcdef&from=ja") == "in:0123456789abcdef"
    assert inbox.alert_external_id("https://calcareers.ca.gov/x/JobPosting.aspx?JobControlId=512345") == "cc:512345"
    a = inbox.alert_external_id("https://jobs.example.com/apply/42?utm=1")
    assert a.startswith("alert:") and a == inbox.alert_external_id("https://jobs.example.com/apply/42")


def test_alert_source_by_sender_domain():
    assert inbox.alert_source("Indeed <alert@indeed.com>") == "Indeed"
    assert inbox.alert_source("Upwork <donotreply@upwork.com>") == "Upwork"
    assert inbox.alert_source("Recruiter <jane@acme.com>") is None


def test_html_body_keeps_job_links():
    m = EmailMessage()
    m.set_content("plain")
    m.add_alternative('<p><a href="https://www.linkedin.com/jobs/view/99">QA Engineer</a></p>', subtype="html")
    assert "QA Engineer (https://www.linkedin.com/jobs/view/99)" in inbox._body(m)


def test_noreply_addresses_never_get_followups():
    for a in ["no-reply@acme.com", "careers@acme.com", "notifications@greenhouse.io", "talent@acme.com"]:
        assert inbox._NOREPLY.search(a)
    assert not inbox._NOREPLY.search("jane.doe@acme.com")


def test_ai_ban_detection():
    assert soq.ai_banned("The use of Artificial Intelligence to complete the SOQ is prohibited and may disqualify you.")
    assert soq.ai_banned("Please refrain from using AI assistance when writing your SOQ.")
    assert soq.ai_banned("Answer the written response in your own words.")
    assert not soq.ai_banned("Submit a two-page Statement of Qualifications.")


def test_soq_markdown_flags_ai_ban_and_audit():
    s = {"prompts": ["Describe your testing experience."], "answers": ["I tested things."],
         "keywords_used": ["quality assurance"], "gaps": [], "filing_notes": ["Final filing date: 1/2/2027"]}
    lines = soq.soq_markdown(s, {"verdict": "minor", "unsupported": [{"quote": "x", "why": "y"}]}, banned=True)
    assert lines[0].startswith("## SOQ draft")
    assert any("own words" in ln for ln in lines) and any("⚠️ minor" in ln for ln in lines)
    assert "### 1. Describe your testing experience." in lines


def test_licensed_roles_skipped():
    assert soq.LICENSED.search("Attorney — Labor Standards Enforcement")
    assert soq.LICENSED.search("Registered Nurse, Safety")
    assert not soq.LICENSED.search("Information Technology Specialist II")
