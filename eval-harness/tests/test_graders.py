import json

from evalh.cases import build
from evalh.graders import grade


def test_cases_are_seeded_and_balanced():
    a, b = build(10), build(10)
    assert [c.prompt for c in a] == [c.prompt for c in b]
    assert {c.family for c in a} == {"math", "constraints", "extract"} and len(a) == 30


def test_math_grader():
    assert grade("math", "$42.50", {"answer": 42.5})[0]
    assert not grade("math", "The answer is $42.50", {"answer": 42.5})[0]   # asked for the number only
    assert not grade("math", "41", {"answer": 42.5})[0]
    assert not grade("math", "I don't know", {"answer": 1})[0]


def test_word_limit_and_banned_word():
    exp = {"kind": "words", "max_words": 5, "must": "test", "ban": "audit"}
    assert grade("constraints", "Every test catches regressions.", exp)[0]
    assert not grade("constraints", "An audit test catches regressions.", exp)[0]
    assert not grade("constraints", "Tests catch many many regressions early.", exp)[0]


def test_bullets_and_json():
    assert grade("constraints", "- a\n- b\n- c", {"kind": "bullets", "count": 3, "ban": "zzz"})[0]
    assert not grade("constraints", "Here:\n- a\n- b\n- c", {"kind": "bullets", "count": 3, "ban": "zzz"})[0]
    exp = {"kind": "json", "topic": "x", "tips": 3}
    assert grade("constraints", json.dumps({"topic": "x", "tips": ["1", "2", "3"]}), exp)[0]
    assert not grade("constraints", "```json\n" + json.dumps({"topic": "x", "tips": ["1", "2", "3"]}) + "\n```", exp)[0]


def test_extract_grader():
    exp = {"company": "A", "title": "T", "remote": True, "salary_min": 1, "salary_max": 2, "min_years": 3,
           "tools": ["pytest", "SQL"]}
    good = dict(exp, tools=["sql", "PYTEST"])
    assert grade("extract", json.dumps(good), exp)[0]
    assert not grade("extract", json.dumps(dict(exp, salary_min=5)), exp)[0]
    assert not grade("extract", "```json\n" + json.dumps(exp) + "\n```", exp)[0]   # "no other text"


def test_every_generated_case_has_a_reachable_pass():
    for c in build(5):
        if c.family == "math":
            assert grade("math", str(c.expected["answer"]), c.expected)[0]
        if c.family == "extract":
            assert grade("extract", json.dumps(c.expected), c.expected)[0]


def test_parse_verdict_handles_fences_and_prose():
    from evalh.run import parse_verdict
    assert parse_verdict('```json\n{"pass": false, "reason": "x"}\n```')["pass"] is False
    assert parse_verdict('Checking... the count is 4.\n{"pass": true, "reason": "ok"}')["pass"] is True
    assert parse_verdict("no verdict here") is None
