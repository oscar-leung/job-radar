"""The run summary published on the GitHub job page must contain counts only (offline).

Every fixture below is synthetic. Each private field is filled with a unique canary string; the
tests fail if any canary shows up in the summary.
"""
import ast
import json
import sys
from pathlib import Path

import pytest

from job_radar import summary as sm
from job_radar.cost import CostMeter

CANARIES = {
    "company": "Zephyrcorp", "title": "Quillmaster Engineer", "url": "https://jobs.example/zq-991",
    "posting_id": "gh:zephyrcorp:4417", "reason": "wombat-automation", "gap": "kumquat-clearance",
    "bullet": "Led the marmalade migration", "gold": "goldlabel-good", "lane": "Narwhal/Ops",
    "judge_reason": "pelican fences", "draft_name": "Zephyrcorp_Quillmaster", "draft_body": "Dear hiring otter",
    "label": "followups for Zephyrcorp", "model": "claude-opus-5-5 at Zephyrcorp", "family": "Zephyr Family",
    "error": "tapir-secret",
}


def result(fit_score, filed):
    return {"posting": {"company": CANARIES["company"], "title": CANARIES["title"], "url": CANARIES["url"],
                        "external_id": CANARIES["posting_id"], "description": CANARIES["bullet"]},
            "score": {"fit_score": fit_score, "fit": "🟢 Strong", "lane": CANARIES["lane"],
                      "location": "Remote-US", "reasons": [CANARIES["reason"]], "gaps": [CANARIES["gap"]],
                      "bullets": [CANARIES["bullet"]] * 3},
            "notion_url": "https://notion.example/" + CANARIES["posting_id"] if filed else None}


@pytest.fixture
def run_files(tmp_path):
    """A runner's working folder after a daily run, a kits run, an eval and a harness run."""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "run_2026-01-01_0800.json").write_text(json.dumps({"fetched": 1, "prefiltered": 1, "results": []}))
    (reports / "run_2026-01-02_0800.json").write_text(json.dumps({
        "fetched": 4321, "prefiltered": 87, "cost_usd": 1.2345, "by_model": {CANARIES["model"]: 1.0},
        "results": [result(91, True), result(72, True), result(55, False), result(40, False), result(12, False)]}))
    (reports / "run_2026-01-02_0800.md").write_text(f"| 91 | {CANARIES['company']} | {CANARIES['title']} |\n")
    for lane, n in (("kits", 3), ("prep", 2), ("soq", 1)):
        (reports / lane).mkdir()
        for i in range(n):
            (reports / lane / f"{CANARIES['draft_name']}_{i}.md").write_text(CANARIES["draft_body"])
    costs = tmp_path / "costs.csv"
    costs.write_text(
        "timestamp,label,calls,usd,by_model\n"
        "2026-01-02T15:00:00+00:00,run,130,1.2345,claude-haiku-5-5=0.0345;claude-opus-5-5=1.2000\n"
        "2026-01-02T15:20:00+00:00,soq,12,0.5000,claude-opus-5-5=0.5000\n"
        "2026-01-02T15:30:00+00:00,kits-v2,9,0.2500,claude-opus-5-5=0.2500\n"
        f"2026-01-02T15:40:00+00:00,{CANARIES['label']},7,0.1000,{CANARIES['model']}=0.1000\n")
    evals = tmp_path / "evals_results"
    evals.mkdir()
    (evals / "live_claude-opus-5-5.json").write_text(json.dumps({
        "model": "claude-opus-5-5", "n": 48, "threshold": 50, "confusion": {"tp": 17, "fp": 5, "fn": 6, "tn": 20},
        "precision": 0.7727, "recall": 0.7391, "f1": 0.7556, "cost_usd": 0.91,
        "best_threshold": {"threshold": 65, "precision": 0.8, "recall": 0.7, "f1": 0.83}, "sweep": [],
        "rows": [{"id": CANARIES["posting_id"], "gold": CANARIES["gold"], "score": 77, "fit": "x",
                  "lane_pred": CANARIES["lane"], "lane_gold": CANARIES["lane"]}]}))
    (evals / "comparison.json").write_text(json.dumps([
        {"model": "claude-haiku-5-5", "n": 48, "precision": 0.61, "recall": 0.9, "f1": 0.73, "best_threshold": 70,
         "best_f1": 0.78, "score_cost_usd": 0.021, "faithfulness": 0.94, "judge_cost_usd": 0.4},
        {"model": "claude-opus-5-5:high", "n": 48, "precision": 0.77, "recall": 0.74, "f1": 0.76,
         "best_threshold": 65, "best_f1": 0.83, "score_cost_usd": 0.55, "faithfulness": None},
        {"model": CANARIES["model"], "n": 3, "precision": 1, "recall": 1, "f1": 1, "best_threshold": 50,
         "best_f1": 1, "score_cost_usd": 0.0}]))
    harness = tmp_path / "harness_results"
    harness.mkdir()
    (harness / "REPORT.md").write_text(CANARIES["judge_reason"])
    (harness / "2026-01-02_0900.json").write_text(json.dumps({
        "summary": {"n_cases_per_family": 40, "models": ["claude-haiku-5-5"], "judge": "claude-opus-5-5",
                    "accuracy": {"claude-haiku-5-5": {"math": 0.875, "extract": 0.975, "all": 0.917,
                                                      CANARIES["family"]: 0.5}},
                    "judge_agreement": 0.983, "judge_agreement_by_family": {"math": 1.0},
                    "judge_false_pass": 2, "judge_false_fail": 4, "truth_failures": 66,
                    "judge_missed_share": 0.03, "n_judged": 360,
                    "false_pass_examples": [{"model": "claude-opus-5-5", "case": "extract-018",
                                             "truth_reason": "x", "judge_reason": CANARIES["judge_reason"]}],
                    "spend_usd": {"claude-haiku-5-5": 0.0337, "judge": 0.8759}},
        "rows": [{"output": CANARIES["judge_reason"]}]}))
    return {"reports_dir": reports, "costs_path": costs, "evals_dir": evals, "harness_dir": harness}


def assert_no_canary(text):
    lowered = text.lower()
    leaked = [k for k, v in CANARIES.items() if v.lower() in lowered]
    assert not leaked, f"summary leaked private fields: {leaked}"
    # single words from the multi-word canaries, in case a field is split before printing
    for word in ("zephyr", "quillmaster", "wombat", "kumquat", "marmalade", "narwhal", "pelican", "otter",
                 "goldlabel", "tapir", "notion.example", "jobs.example"):
        assert word not in lowered, f"summary leaked '{word}'"


def test_summary_reports_the_counts(run_files):
    out = sm.build_summary(**run_files, threshold=50)
    assert "| 4321 | 87 | 5 | 3 | 2 | $1.23 |" in out               # latest run file, not the older one
    assert "| 85-100 | 1 |" in out and "| 50-69 | 1 |" in out and "| 0-29 | 1 |" in out
    assert "| kits | 3 |" in out and "| prep | 2 |" in out and "| soq | 1 |" in out and "| sweep |" not in out
    assert "| run | 1 | 130 | $1.23 |" in out and "| kits | 1 | 9 | $0.25 |" in out
    assert "| **total** | 4 | 158 | $2.08 |" in out
    assert "| claude-opus-5-5 | $1.95 |" in out and "| claude-haiku-5-5 | $0.03 |" in out
    assert "| claude-opus-5-5 | 48 | 50 | 17 | 5 | 6 | 20 | 77% | 74% | 76% | 65 (83% F1) | $0.91 |" in out
    assert "| claude-opus-5-5:high | 48 | 77% | 74% | 76% | 65 (83% F1) | n/a | $0.55 | n/a |" in out
    assert "40 cases per family, 360 outputs judged by claude-opus-5-5." in out
    assert "| 98% | 2 | 4 | 66 | 3% | $0.88 |" in out


def test_summary_never_prints_private_fields(run_files):
    assert_no_canary(sm.build_summary(**run_files, threshold=50))


def test_unknown_labels_models_and_families_are_printed_as_other(run_files):
    out = sm.build_summary(**run_files)
    assert "| other | 1 | 7 | $0.10 |" in out          # cost label that is not one of the lanes
    assert "| other | $0.10 |" in out                   # model id that is not a model id
    assert "| other | 3 |" in out                       # comparison row with a made-up model
    assert sm._label("kits-v2") == "kits" and sm._label("run-dry") == "run-dry" and sm._label("runaway") == "other"
    assert sm._model("claude-opus-5-5:high") == "claude-opus-5-5:high"
    for bad in ("gpt", "claude-x | [link](https://e.example)", "claude-opus-5-5\nZephyrcorp", None, 7):
        assert sm._model(bad) == "other"
    assert sm._family("math") == "math" and sm._family("Zephyr Family") == "other"


def test_text_in_number_fields_is_never_echoed(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "run_2026-01-02_0800.json").write_text(json.dumps({
        "fetched": CANARIES["company"], "prefiltered": [CANARIES["title"]], "cost_usd": CANARIES["url"],
        "results": [{"score": {"fit_score": CANARIES["bullet"]}, "notion_url": CANARIES["url"]}, "stray text"]}))
    out = sm.build_summary(reports_dir=reports)
    assert "| 0 | 0 | 1 | 0 | 1 | n/a |" in out
    assert_no_canary(out)


@pytest.mark.parametrize("content", ['{"fetched": 3, "results": "tapir-secret"}', "tapir-secret not json",
                                     '["tapir-secret"]', ""])
def test_broken_report_is_unavailable_not_quoted(tmp_path, content):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "run_2026-01-02_0800.json").write_text(content)
    (reports / "soq").mkdir()
    (reports / "soq" / "a.md").write_text("x")
    out = sm.build_summary(reports_dir=reports, costs_path=tmp_path / "missing.csv")
    assert "tapir" not in out
    assert "unavailable" in out or "| Fetched |" in out
    assert "| soq | 1 |" in out                           # one bad section does not hide the others


def test_nothing_to_count(tmp_path):
    out = sm.build_summary(reports_dir=tmp_path / "reports", costs_path=tmp_path / "costs.csv",
                           evals_dir=tmp_path / "e", harness_dir=tmp_path / "h")
    assert "Nothing to count" in out and "###" not in out


def test_summary_matches_the_report_the_radar_really_writes(tmp_path):
    """Feed it the file cmd_run writes, so a change to the report shape shows up here."""
    import job_radar.__main__ as m
    s = m.Settings()
    object.__setattr__(s, "reports_dir", tmp_path)
    meter = CostMeter(budget_usd=5)
    meter.add("claude-opus-5-5", {"input_tokens": 100_000, "output_tokens": 10_000})
    m._write_report(s, [result(88, True), result(49, False)], meter, fetched=900, prefiltered=30)
    meter.log(tmp_path / "costs.csv", "run")
    out = sm.build_summary(reports_dir=tmp_path, costs_path=tmp_path / "costs.csv", threshold=50)
    assert "| 900 | 30 | 2 | 1 | 1 | $0.60 |" in out
    assert "| run | 1 | 1 | $0.60 |" in out and "| claude-opus-5-5 | $0.60 |" in out
    assert_no_canary(out)


def test_cli_prints_markdown_and_exits_zero(run_files, capsys):
    rc = sm.main(["--reports", str(run_files["reports_dir"]), "--costs", str(run_files["costs_path"]),
                  "--evals", str(run_files["evals_dir"]), "--harness", str(run_files["harness_dir"]),
                  "--threshold", "70"])
    out = capsys.readouterr().out
    assert rc == 0 and out.startswith("## Run summary (counts only)")
    assert "At or above 70" in out and "| 4321 | 87 | 5 | 2 | 2 | $1.23 |" in out
    assert_no_canary(out)


def test_cli_defaults_do_not_fail_in_an_empty_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert sm.main([]) == 0
    assert "Nothing to count" in capsys.readouterr().out


def test_summary_module_uses_only_the_standard_library():
    """The harness workflow runs it with PYTHONPATH=src and none of the package's dependencies."""
    tree = ast.parse(Path(sm.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports: they would pull in the package's dependencies"
            imported.add(node.module.split(".")[0])
    assert imported - {"__future__"} <= set(sys.stdlib_module_names), imported
