"""Privacy guard for the GitHub workflows (offline).

Run reports, drafts and eval rows hold resume-based text, target employers and hand labels.
On a public repo anyone signed in to GitHub can download a run's uploaded files, so no workflow
may upload them. These tests fail if an upload step comes back, if a step is pointed at a
private path, or if anything but the counts-only summary is written to the job summary page.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOWS = sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")])

# Any "upload ... artifact" action, whoever publishes it (actions/upload-artifact,
# actions/upload-pages-artifact, a fork of either).
UPLOAD_ACTION = re.compile(r"upload-[\w-]*artifact", re.I)
# Files that must never be handed to an action that stores or publishes them.
PRIVATE_PATHS = ("reports", "costs.csv", "evals/results", "labels.jsonl", "resume.md", ".env")
# The one command allowed to write to the job summary page.
SUMMARY_COMMAND = re.compile(r'^python -m job_radar\.summary( --[a-z]+ \S+)* >> "\$GITHUB_STEP_SUMMARY"$')
# Workflows that run a lane or an eval and so must report counts.
REPORTING = ("radar-daily.yml", "kits.yml", "soq.yml", "inbox.yml", "eval.yml", "eval-harness.yml")


def steps(workflow: dict):
    for job_name, job in (workflow.get("jobs") or {}).items():
        for i, step in enumerate(job.get("steps") or []):
            yield f"{job_name} step {i + 1}", step


def upload_steps(workflow: dict) -> list[str]:
    """Steps that use an artifact-upload action."""
    return [where for where, step in steps(workflow) if UPLOAD_ACTION.search(str(step.get("uses", "")))]


def private_path_steps(workflow: dict) -> list[str]:
    """Steps that pass a private path to an action (upload, cache, pages, release...)."""
    bad = []
    for where, step in steps(workflow):
        if "uses" not in step:
            continue
        args = str(step.get("with", ""))
        bad += [f"{where}: {p}" for p in PRIVATE_PATHS if p in args]
    return bad


def summary_writes(workflow: dict) -> list[str]:
    """Every shell line that touches the job summary page."""
    return [line.strip() for _, step in steps(workflow)
            for line in str(step.get("run", "")).splitlines() if "GITHUB_STEP_SUMMARY" in line]


def test_workflows_found():
    assert len(WORKFLOWS) >= 8


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_is_valid_yaml_with_jobs(path):
    doc = yaml.safe_load(path.read_text())
    assert isinstance(doc, dict) and doc.get("jobs"), f"{path.name} has no jobs"
    assert all(job.get("steps") for job in doc["jobs"].values())


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_uploads_artifacts(path):
    text = path.read_text()
    found = upload_steps(yaml.safe_load(text))
    assert not found, (f"{path.name} uploads run files ({', '.join(found)}). Anyone signed in to GitHub can "
                       "download them from a public repo. Use `python -m job_radar.summary` instead.")
    # Also catches a commented-out or oddly indented step that the parser would not see.
    assert not UPLOAD_ACTION.search(text), f"{path.name} mentions an artifact-upload action"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_action_is_given_a_private_path(path):
    found = private_path_steps(yaml.safe_load(path.read_text()))
    assert not found, f"{path.name} hands private files to an action: {found}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_only_the_counts_summary_writes_to_the_job_summary(path):
    for line in summary_writes(yaml.safe_load(path.read_text())):
        assert SUMMARY_COMMAND.match(line), f"{path.name}: only the counts-only summary may be published: {line}"


@pytest.mark.parametrize("name", REPORTING)
def test_reporting_workflows_publish_the_counts_summary(name):
    doc = yaml.safe_load((WORKFLOW_DIR / name).read_text())
    assert summary_writes(doc), f"{name} should end with `python -m job_radar.summary`"
    summary_step = next(s for _, s in steps(doc) if "job_radar.summary" in str(s.get("run", "")))
    assert "always()" in str(summary_step.get("if", "")), f"{name}: the summary should run even after a failure"


# --- the guard itself: prove it trips when a leak is put back ----------------
def _wf(*step_list):
    return {"jobs": {"radar": {"steps": list(step_list)}}}


@pytest.mark.parametrize("uses", [
    "actions/upload-artifact@v4",
    "actions/upload-artifact@a8a3f3ad30e3422c9c7b888a15615d19a852ae32",
    "Actions/Upload-Artifact@v3",
    "actions/upload-pages-artifact@v3",
    "someone/upload-artifact-fork@v1",
])
def test_guard_catches_a_reintroduced_upload_step(uses):
    doc = _wf({"run": "python -m job_radar run"}, {"uses": uses, "with": {"name": "x", "path": "out/"}})
    assert upload_steps(doc) == ["radar step 2"]


def test_guard_catches_an_upload_in_raw_workflow_text(tmp_path):
    text = ("jobs:\n  radar:\n    steps:\n      - run: echo hi\n"
            "      - uses: actions/upload-artifact@v4\n        with: { name: radar-report, path: reports/ }\n")
    assert upload_steps(yaml.safe_load(text)) == ["radar step 2"]
    assert UPLOAD_ACTION.search(text)
    assert private_path_steps(yaml.safe_load(text)) == ["radar step 2: reports"]


def test_guard_catches_private_paths_given_to_other_actions():
    doc = _wf({"uses": "actions/cache/save@v4", "with": {"path": "reports/\ncosts.csv", "key": "k"}},
              {"uses": "actions/cache/save@v4", "with": {"path": "data/seen.json", "key": "k"}})
    assert private_path_steps(doc) == ["radar step 1: reports", "radar step 1: costs.csv"]


@pytest.mark.parametrize("line", [
    'cat reports/run_*.md >> "$GITHUB_STEP_SUMMARY"',
    'python -m job_radar.summary >> "$GITHUB_STEP_SUMMARY"; cat costs.csv >> "$GITHUB_STEP_SUMMARY"',
    "cat evals/results/comparison.md >> $GITHUB_STEP_SUMMARY",
])
def test_guard_rejects_other_writes_to_the_job_summary(line):
    assert not SUMMARY_COMMAND.match(line)


@pytest.mark.parametrize("line", [
    'python -m job_radar.summary >> "$GITHUB_STEP_SUMMARY"',
    'python -m job_radar.summary --threshold "$RADAR_FIT_THRESHOLD" >> "$GITHUB_STEP_SUMMARY"',
    'python -m job_radar.summary --evals evals/results >> "$GITHUB_STEP_SUMMARY"',
])
def test_guard_accepts_the_counts_summary_command(line):
    assert SUMMARY_COMMAND.match(line)
