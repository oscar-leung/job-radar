"""Privacy guard for log lines (offline).

GitHub shows the Actions logs of a public repo to everyone. These tests run the lanes with fake
mail, fake model replies and a fake tracker whose every private field is a made-up marker
string, and fail if a marker reaches stdout, stderr or a log record while GITHUB_ACTIONS is set.
The last part reads the source: every value handed to a log, print or exit call must be on a
reviewed list or wrapped in job_radar.privacy.ref / why.
"""
import ast
import datetime
import logging
import sys
import types
from pathlib import Path

import pytest
import requests

from job_radar import inbox, ingest, kits, privacy, soq, sweep
from job_radar.ingest import Posting

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "job_radar"

# Made-up values. None of them may show up on a public log.
REPLY = {"company": "Zephyrine Robotics", "role": "Quality Wrangler",
         "summary": "onsite loop Tuesday with Dana Quill"}
FAILED = "Marmot Avionics"            # follow-up draft fails for this employer
DECLINED = "Lanternfish Labs"         # the model says: no follow-up
DRAFTED = "Okapi Freight"             # a follow-up is drafted for this one
REASON = "Priya Vole already answered on the 3rd"
SUBJECT = "Wombat Logistics is hiring a Test Pilot"
ERROR_TEXT = "404 for url https://jobs.example.test/zephyrine/quality-wrangler-42"
JOB_ID = "li:4242424242"
MARKERS = [*REPLY.values(), FAILED, DECLINED, DRAFTED, REASON, SUBJECT, "Wombat", ERROR_TEXT,
           "jobs.example.test", JOB_ID, "Dana", "Priya"]


@pytest.fixture(params=["public", "local"])
def mode(request, monkeypatch):
    if request.param == "public":
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    return request.param


@pytest.fixture
def seen_output(capsys, caplog):
    """Everything a run wrote: stdout, stderr and log records."""
    caplog.set_level(logging.DEBUG)

    def read() -> str:
        out = capsys.readouterr()
        return out.out + out.err + caplog.text
    return read


def leaked(text: str) -> list[str]:
    return [m for m in MARKERS if m in text]


# --- the helpers ---------------------------------------------------------------
@pytest.mark.parametrize("env,expected", [
    ({}, False), ({"GITHUB_ACTIONS": "true"}, True), ({"CI": "true"}, True), ({"CI": "1"}, True),
    ({"GITHUB_ACTIONS": "false", "CI": ""}, False), ({"GITHUB_ACTIONS": " True "}, True),
])
def test_public_logs_follows_the_runner(monkeypatch, env, expected):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert privacy.public_logs() is expected


def test_ref_and_why_keep_detail_locally():
    assert privacy.ref(REPLY["company"]) == REPLY["company"]
    assert privacy.why(ValueError(ERROR_TEXT)) == ERROR_TEXT
    assert privacy.why(KeyError()) == "KeyError"


def test_ref_and_why_hide_detail_on_a_public_log(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert privacy.ref(REPLY["company"]) == "[hidden]"
    assert privacy.why(ValueError(ERROR_TEXT)) == "ValueError"
    http = requests.HTTPError(ERROR_TEXT, response=types.SimpleNamespace(status_code=404))
    assert privacy.why(http) == "HTTPError (HTTP 404)"
    api = type("RateLimitError", (Exception,), {"status_code": 429})(ERROR_TEXT)
    assert privacy.why(api) == "RateLimitError (HTTP 429)"


def test_an_uncaught_error_does_not_print_its_text(mode, capsys):
    def boom():
        raise RuntimeError(ERROR_TEXT)

    if mode == "local":
        with pytest.raises(RuntimeError):
            privacy.run_guarded(boom)
        return
    with pytest.raises(SystemExit) as stop:
        privacy.run_guarded(boom)
    err = capsys.readouterr().err
    assert stop.value.code == 1
    assert "RuntimeError" in err and "in boom" in err and not leaked(err)


def test_the_command_line_entry_point_is_guarded(monkeypatch, capsys):
    import job_radar.__main__ as m
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(m, "_main", lambda: (_ for _ in ()).throw(requests.HTTPError(ERROR_TEXT)))
    with pytest.raises(SystemExit):
        m.main()
    assert not leaked(capsys.readouterr().err)


# --- follow-ups lane: replies and drafts ---------------------------------------
class Monday(datetime.date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 21)


def _row(company: str) -> dict:
    return {"id": f"page-{company[:4]}", "t": {"Company": company, "Role / Title": REPLY["role"], "Notes": ""}}


@pytest.fixture
def followups(monkeypatch, tmp_path):
    """run_followups with fake mail, model and tracker. Returns (run, notion_comments)."""
    from job_radar import notion_out
    comments, writes = [], []

    class Tracker:
        h, db = {}, "db"

        def __init__(self, *a):
            pass

        def _query_all(self, flt):
            return [_row(FAILED), _row(DECLINED), _row(DRAFTED)] if "and" in flt else [_row(REPLY["company"])]

        def text(self, row, column):
            return row["t"].get(column, "")

        def append_blocks(self, page, lines):
            writes.append(lines)

    def fake_fetch(m, query, limit=200):
        if query.startswith("newer_than:2d"):
            return [{"from": "ATS <no-reply@ats.example>", "to": "me@example.com", "subject": "boom", "body": ""},
                    {"from": "Dana Quill <dana@zephyrine.example>", "to": "me@example.com",
                     "subject": SUBJECT, "body": REPLY["summary"]}]
        company = query.split('"')[1] if query.startswith('"') else "x"
        domain = "".join(c for c in company.lower() if c.isalnum()) + ".example"
        return [{"from": f"Priya Vole <priya@{domain}>", "to": "me@example.com", "subject": SUBJECT,
                 "date": "", "body": "thanks for applying"}]

    def fake_ask(client, meter, model, system, user, tool, max_tokens=0):
        if tool["name"] == "record_reply":
            if "Subject: boom" in user:
                raise ValueError(ERROR_TEXT)
            return {"is_employer_reply": True, "kind": "interview", "time_sensitive": True, **REPLY}
        if FAILED in user:
            raise requests.HTTPError(ERROR_TEXT)
        return {"send": DRAFTED in user, "reason": REASON, "subject": "Following up", "body": "Hello"}

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=lambda: object()))
    monkeypatch.setattr(inbox, "dt", types.SimpleNamespace(date=Monday, timedelta=datetime.timedelta))
    monkeypatch.setattr(inbox, "_imap", lambda: types.SimpleNamespace(logout=lambda: None))
    monkeypatch.setattr(inbox, "_creds", lambda: ("me@example.com", "x"))
    monkeypatch.setattr(inbox, "load_resume", lambda s: "cv")
    monkeypatch.setattr(inbox, "fetch", fake_fetch)
    monkeypatch.setattr(inbox, "_ask", fake_ask)
    monkeypatch.setattr(inbox, "_notion_comment", lambda s, text: comments.append(text))
    monkeypatch.setattr(notion_out, "NotionTracker", Tracker)
    monkeypatch.setattr(notion_out, "_request", lambda *a, **k: writes.append(k))
    settings = types.SimpleNamespace(notion_token="t", notion_database_id="d", costs_path=tmp_path / "costs.csv")
    return (lambda: inbox.run_followups(settings, max_send=5, max_usd=3.0)), comments


def test_followups_log_counts_only_on_a_public_log(followups, mode, seen_output):
    run, comments = followups
    stats = run()
    text = seen_output()
    assert (stats["replies"], stats["updated"], stats["followups"]) == (1, 1, 1)
    assert "replies 1" in text and "follow-ups ready to send 1" in text
    # The detail still reaches the candidate: it is in the Notion comment either way.
    assert REPLY["company"] in comments[0] and REPLY["summary"] in comments[0]
    if mode == "public":
        assert not leaked(text), f"a public log names {leaked(text)}"
        assert "time-sensitive 1" in text
        assert "follow-up draft failed [hidden]: HTTPError" in text
    else:  # the same run, locally: proves this test would see a leak
        assert {REPLY["company"], REPLY["summary"], FAILED, DECLINED, REASON, ERROR_TEXT} <= set(leaked(text))


# --- alerts lane ----------------------------------------------------------------
def test_alerts_log_counts_only_on_a_public_log(monkeypatch, tmp_path, mode, seen_output):
    mails = [{"from": "LinkedIn <jobs@linkedin.com>", "subject": SUBJECT, "body": "boom"},
             {"from": "LinkedIn <jobs@linkedin.com>", "subject": "3 new jobs", "body": "ok"}]

    def fake_ask(client, meter, model, system, user, tool, max_tokens=0):
        if "boom" in user:
            raise ValueError(ERROR_TEXT)
        return {"jobs": [{"title": REPLY["role"], "company": REPLY["company"],
                          "url": "https://www.linkedin.com/jobs/view/4242424242"}]}

    def fake_score(*a):
        raise ValueError(f"invalid literal for int() with base 10: '{REPLY['summary']}'")

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=lambda: object()))
    monkeypatch.setattr(inbox, "_imap", lambda: types.SimpleNamespace(logout=lambda: None))
    monkeypatch.setattr(inbox, "load_resume", lambda s: "cv")
    monkeypatch.setattr(inbox, "fetch", lambda m, query, limit=200: mails)
    monkeypatch.setattr(inbox, "_ask", fake_ask)
    monkeypatch.setattr(inbox.sc, "score", fake_score)
    settings = types.SimpleNamespace(notion_token="", notion_database_id="", model_score="claude-opus-5-5",
                                     prompts_dir=ROOT / "prompts", costs_path=tmp_path / "costs.csv")
    stats = inbox.run_alerts(settings, days=2, max_usd=6.0, write_notion=False)
    text = seen_output()
    assert stats["emails"] == 2 and stats["jobs"] == 1 and stats["tickets"] == 0
    if mode == "public":
        assert not leaked(text), f"a public log names {leaked(text)}"
        assert "extract failed for one LinkedIn email ([hidden]): ValueError" in text
        assert "score failed [hidden]: ValueError" in text
    else:
        assert {SUBJECT, ERROR_TEXT, JOB_ID, REPLY["summary"]} <= set(leaked(text))


# --- radar run: a posting the model could not score ----------------------------
def test_run_does_not_name_a_skipped_posting_on_a_public_log(monkeypatch, tmp_path, mode, seen_output):
    import job_radar.__main__ as m
    from job_radar import notion_out
    posts = [Posting("Greenhouse", REPLY["company"], JOB_ID, REPLY["role"], "Remote", "https://x.example/1", "d")]

    def unusable(*a):
        raise ValueError(ERROR_TEXT)

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=lambda: object()))
    monkeypatch.setattr(m, "fetch_all", lambda cfg: posts)
    monkeypatch.setattr(m, "load_resume", lambda s: "cv")
    monkeypatch.setattr(m, "_companies", lambda s: {"greenhouse": ["x"]})
    monkeypatch.setattr(m.sc, "is_relevant", unusable)
    monkeypatch.setattr(notion_out, "NotionTracker", lambda *a: types.SimpleNamespace(exists=lambda x: False))
    s = m.Settings()
    for k, v in {"seen_path": tmp_path / "seen.json", "reports_dir": tmp_path, "costs_path": tmp_path / "c.csv",
                 "workers": 1, "fit_threshold": 50, "max_scored": 10}.items():
        object.__setattr__(s, k, v)
    m.cmd_run(s, dry_run=False, limit=None)
    text = seen_output()
    assert "scored=0 skipped=1" in text
    if mode == "public":
        assert not leaked(text), f"a public log names {leaked(text)}"
        assert "skipped [hidden] ([hidden]): ValueError" in text
    else:
        assert {JOB_ID, REPLY["role"], ERROR_TEXT} <= set(leaked(text))


# --- fetches for tracker rows (kits, prep, sweep, SOQ) -------------------------
URL = "https://jobs.example.test/zephyrine/quality-wrangler-42"


@pytest.mark.parametrize("fetch", [
    lambda: kits.fetch_jd("", URL),
    lambda: kits.fetch_jd("gh:zephyrine:quality-wrangler-42"),
    lambda: soq.fetch_posting(URL),
    lambda: sweep._jd_text(URL),
    lambda: ingest.workday_description("wd:zephyrine|wd5|jobs:/job/quality-wrangler-42"),
], ids=["kits-url", "kits-id", "soq", "sweep", "workday-detail"])
def test_a_failed_fetch_for_a_tracker_row_does_not_name_it(monkeypatch, mode, seen_output, fetch):
    def refuse(url, **kw):
        raise requests.ConnectionError(f"could not reach {url} ({ERROR_TEXT})")

    monkeypatch.setattr(requests, "get", refuse)
    fetch()
    text = seen_output()
    assert "ConnectionError" in text or "could not reach" in text
    hidden = ["zephyrine", "quality-wrangler", ERROR_TEXT]
    found = [m for m in hidden if m in text]
    assert (not found) if mode == "public" else found


# --- the source: what may be handed to a log, print or exit call ---------------
LOG_METHODS = {"debug", "info", "warning", "error", "critical"}
WRAPPERS = {"ref", "why", "len"}        # these never return private text on a public log
# Calls that print an error's own text or the live stack.
BANNED = {"exception", "print_exc", "print_exception", "print_stack", "format_exc"}

# Values that may be written as they are, by file. Each was read and is a count, an amount, a
# setting, a fixed label from the code, or something already public in config/companies.yaml.
# Not on the list and not wrapped in ref() or why() = the test fails. Do not add an employer,
# role, posting id, link, email field, model-written text or a bare exception here.
APPROVED = {
    "__main__.py": {
        "before - len(pre)", "cap", "meter.spent", "min(i + len(chunk), len(queue))", "scored", "skipped", "hits",
        "settings.max_run_usd", "settings.seen_days", "settings.fit_threshold",
        "status", "ats", "slug", "n",                             # check-boards: boards from companies.yaml
        "m", "title", "url", "db_id", "settings.notion_database_id",  # init-notion: prints the new tracker id on purpose
    },
    "inbox.py": {"src", "len(jobs) - stats['tickets']", "json.dumps(stats)", "counts"},
    "ingest.py": {"ats", "slug", "t", "term", "url"},             # boards from companies.yaml
    "kits.py": {"effort", "revise", "redo", "res.type", "label", "b.id", "revised", "verdicts", "meter.spent"},
    "prep.py": {"res.type", "verdicts", "meter.spent"},
    "soq.py": {"res.type", "meter.spent"},
    "sweep.py": {"res.result.type", "batch.id", "done", "out_dir", "meter.spent"},
    "maintenance.py": {"stats"},                                  # block counts; not run by any workflow
    "notion_out.py": {"r.status_code", "wait", "ref"},            # `ref` here is the --parent text the user typed
    "web_watch.py": {"brief[:60]", "(w.get('name') if isinstance(w, dict) else brief)[:40]"},  # companies.yaml
    "privacy.py": {"crash_report(error)"},
    "summary.py": {"main()"},                                     # build_summary is covered by test_summary.py
    "compare_models.py": {"spec", "model", "i", "cap", "total_spent", "b.id", "row", "'\\n'.join(md)"},
}
SCANNED = [*sorted(SRC.glob("*.py")), ROOT / "evals" / "compare_models.py"]


def _is_public_check(test: ast.expr) -> bool:
    return isinstance(test, ast.Call) and getattr(test.func, "id", "") == "public_logs"


def _values(expr: ast.expr):
    """The expressions whose text ends up in the output of one log / print argument."""
    if isinstance(expr, ast.Constant):
        return
    if isinstance(expr, ast.JoinedStr):
        for part in expr.values:
            if isinstance(part, ast.FormattedValue):
                yield from _values(part.value)
    elif isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mod)):
        yield from _values(expr.left)
        yield from _values(expr.right)
    elif isinstance(expr, ast.IfExp):
        if not _is_public_check(expr.test):       # `a if public_logs() else b`: b is local only
            yield from _values(expr.orelse)
        yield from _values(expr.body)
    elif isinstance(expr, ast.Call) and getattr(expr.func, "id", "") in WRAPPERS:
        return
    else:
        yield ast.unparse(expr)


def emitted(source: str) -> list[tuple[int, str]]:
    """(line, expression) for every value a log, print, exit or stdout/stderr write is given."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name in BANNED or any(k.arg in ("exc_info", "stack_info") for k in node.keywords):
            found.append((node.lineno, f"{name}(...) prints an error's own text"))
            continue
        is_log = isinstance(f, ast.Attribute) and name in LOG_METHODS
        is_write = (isinstance(f, ast.Attribute) and name == "write"
                    and ast.unparse(f.value) in ("sys.stdout", "sys.stderr"))
        if is_log or is_write or (isinstance(f, ast.Name) and name in ("print", "SystemExit")):
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                found += [(node.lineno, value) for value in _values(arg)]
    return found


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: p.name)
def test_every_logged_value_is_reviewed_or_wrapped(path):
    allowed = APPROVED.get(path.name, set())
    if path.name == "summary.py":   # its one stdout write is the counts-only summary itself
        allowed = allowed | {v for _, v in emitted(path.read_text()) if v.startswith("build_summary(")}
    new = [f"line {line}: {value}" for line, value in emitted(path.read_text()) if value not in allowed]
    assert not new, (f"{path.name} writes values nobody has reviewed for a public log: {new}. Wrap names, ids, "
                     "links and model text in privacy.ref(), errors in privacy.why(), or add a count or fixed "
                     "label to APPROVED in this file.")


def test_the_reviewed_list_has_no_leftovers():
    """An entry nothing uses any more would quietly pre-approve a future line."""
    for path in SCANNED:
        used = {value for _, value in emitted(path.read_text())}
        assert APPROVED.get(path.name, set()) <= used, f"{path.name}: {APPROVED[path.name] - used}"
    assert set(APPROVED) <= {p.name for p in SCANNED}


@pytest.mark.parametrize("line,flagged", [
    ('log.warning("skipped %s (%s): %s", p.external_id, p.title, err)', ["p.external_id", "p.title", "err"]),
    ('log.info("no follow-up for %s: %s", company, f["reason"])', ["company", "f['reason']"]),
    ('print(summary)', ["summary"]),
    ('print(f"{row[\'Company\']} scored {n}")', ["row['Company']", "n"]),
    ('log.info("draft for " + role)', ["role"]),
    ('logging.getLogger("x").error("failed: %s" % e)', ["e"]),
    ('sys.stderr.write(str(e))', ["str(e)"]),
    ('raise SystemExit(f"bad reply from {company}")', ["company"]),
    ('print(counts if public_logs() else summary)', ["counts"]),
    ('print(summary if not public_logs() else counts)', ["counts", "summary"]),   # only the plain form is trusted
    ('log.warning("skipped %s: %s", ref(p.external_id), why(err))', []),
    ('log.info("rows: %d", len(rows))', []),
])
def test_the_source_check_sees_what_a_line_writes(line, flagged):
    assert [value for _, value in emitted(line)] == flagged


@pytest.mark.parametrize("line", [
    'log.exception("kit failed")', 'log.warning("kit failed", exc_info=True)', 'traceback.print_exc()',
])
def test_the_source_check_rejects_calls_that_print_error_text(line):
    assert "prints an error's own text" in emitted(line)[0][1]
