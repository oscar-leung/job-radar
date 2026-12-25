"""Counts-only run summary for the GitHub Actions job page.

    python -m job_radar.summary >> "$GITHUB_STEP_SUMMARY"

Run reports, drafts and eval results hold resume-based text, target employers and hand labels.
Anyone signed in to GitHub can download the artifacts of a public repo, so the workflows no
longer upload those files. This module is what they publish instead: numbers only.

The privacy rule is enforced by construction, not by care at each call site:
  * every value printed goes through `_int`, `_usd` or `_pct`, which only ever emit digits;
  * the only strings copied from a file are model ids and cost labels, and those must match a
    fixed pattern or a fixed list, otherwise they are printed as "other";
  * a section that cannot be read prints "unavailable", never the error text.

Standard library only, so it also runs where the package's dependencies are not installed
(`PYTHONPATH=src python -m job_radar.summary ...`).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

MODEL_ID = re.compile(r"^claude-[a-z0-9.-]{1,32}(:(low|medium|high|xhigh|max))?$")
FAMILY_ID = re.compile(r"^[a-z]{1,20}$")
COST_LABELS = ("run-dry", "run", "alerts", "followups", "kits", "prep", "soq", "sweep")
DRAFT_DIRS = ("kits", "prep", "soq", "sweep")
SCORE_BANDS = ((85, 100), (70, 84), (50, 69), (30, 49), (0, 29))
OTHER = "other"


# --- the only ways a value reaches the output -----------------------------
def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return 0


def _float(v) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def _usd(v) -> str:
    f = _float(v)
    return "n/a" if f is None else f"${f:.2f}"


def _pct(v) -> str:
    f = _float(v)
    return "n/a" if f is None else f"{f:.0%}"


def _model(v) -> str:
    return v if isinstance(v, str) and MODEL_ID.match(v) else OTHER


def _family(v) -> str:
    return v if isinstance(v, str) and FAMILY_ID.match(v) else OTHER


def _label(v) -> str:
    """Cost labels are written by the code ("kits", "kits-v2", "run-dry"...). A user-chosen
    suffix is dropped; anything unknown is "other"."""
    if isinstance(v, str):
        for known in COST_LABELS:
            if v == known or v.startswith(known + "-"):
                return known
    return OTHER


def _json(path: Path):
    return json.loads(path.read_text())


def _latest(folder: Path, pattern: str) -> Path | None:
    files = sorted(folder.glob(pattern)) if folder.is_dir() else []
    return files[-1] if files else None


# --- sections --------------------------------------------------------------
def radar_section(reports_dir: Path, threshold: int) -> list[str]:
    """Latest reports/run_*.json: how many postings were fetched, scored and filed."""
    path = _latest(reports_dir, "run_*.json")
    if path is None:
        return []
    data = _json(path)
    results = data.get("results") or []
    scores = [_int((r.get("score") or {}).get("fit_score")) for r in results if isinstance(r, dict)]
    filed = sum(bool(r.get("notion_url")) for r in results if isinstance(r, dict))
    lines = ["### Radar run", "",
             "| Fetched | New after free filters | Scored | "
             f"At or above {_int(threshold)} | Filed in Notion | Cost |",
             "|---|---|---|---|---|---|",
             f"| {_int(data.get('fetched'))} | {_int(data.get('prefiltered'))} | {len(scores)} | "
             f"{sum(s >= threshold for s in scores)} | {filed} | {_usd(data.get('cost_usd'))} |", ""]
    if scores:
        lines += ["| Fit score band | Postings |", "|---|---|"]
        lines += [f"| {lo}-{hi} | {sum(lo <= s <= hi for s in scores)} |" for lo, hi in SCORE_BANDS]
        lines.append("")
    return lines


def drafts_section(reports_dir: Path) -> list[str]:
    """How many draft files each lane wrote. File names carry employer names, so only count them."""
    counts = {d: len(list((reports_dir / d).glob("*.md"))) for d in DRAFT_DIRS if (reports_dir / d).is_dir()}
    if not counts:
        return []
    return ["### Drafts written", "", "| Lane | Drafts |", "|---|---|",
            *[f"| {d} | {n} |" for d, n in counts.items()], ""]


def costs_section(costs_path: Path) -> list[str]:
    """costs.csv grouped by lane and by model."""
    if not costs_path.is_file():
        return []
    by_label: dict[str, list[float]] = {}
    by_model: dict[str, float] = {}
    with costs_path.open(newline="") as f:
        for row in csv.DictReader(f):
            agg = by_label.setdefault(_label(row.get("label")), [0, 0, 0.0])
            agg[0] += 1
            agg[1] += _int(row.get("calls"))
            agg[2] += _float(row.get("usd")) or 0.0
            for part in (row.get("by_model") or "").split(";"):
                model, _, usd = part.partition("=")
                if model:
                    by_model[_model(model)] = by_model.get(_model(model), 0.0) + (_float(usd) or 0.0)
    if not by_label:
        return []
    lines = ["### Spend", "", "| Lane | Runs | Model calls | Cost |", "|---|---|---|---|"]
    lines += [f"| {k} | {_int(v[0])} | {_int(v[1])} | {_usd(v[2])} |" for k, v in sorted(by_label.items())]
    lines += [f"| **total** | {sum(_int(v[0]) for v in by_label.values())} | "
              f"{sum(_int(v[1]) for v in by_label.values())} | {_usd(sum(v[2] for v in by_label.values()))} |", ""]
    if by_model:
        lines += ["| Model | Cost |", "|---|---|", *[f"| {m} | {_usd(v)} |" for m, v in sorted(by_model.items())], ""]
    return lines


def evals_section(results_dir: Path) -> list[str]:
    """Live eval and model comparison: sample size, confusion counts and rates. Never the rows."""
    lines: list[str] = []
    live = sorted(results_dir.glob("live_*.json")) if results_dir.is_dir() else []
    if live:
        lines += ["### Live eval against hand labels", "",
                  "| Model | n | Cutoff | TP | FP | FN | TN | Precision | Recall | F1 | Best cutoff | Cost |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for path in live:
            d = _json(path)
            c = d.get("confusion") or {}
            best = d.get("best_threshold") or {}
            lines.append(
                f"| {_model(d.get('model'))} | {_int(d.get('n'))} | {_int(d.get('threshold'))} | "
                f"{_int(c.get('tp'))} | {_int(c.get('fp'))} | {_int(c.get('fn'))} | {_int(c.get('tn'))} | "
                f"{_pct(d.get('precision'))} | {_pct(d.get('recall'))} | {_pct(d.get('f1'))} | "
                f"{_int(best.get('threshold'))} ({_pct(best.get('f1'))} F1) | {_usd(d.get('cost_usd'))} |")
        lines.append("")
    comparison = results_dir / "comparison.json"
    if comparison.is_file():
        lines += ["### Model comparison", "",
                  "| Model | n | Precision | Recall | F1 | Best cutoff | Bullet faithfulness | Scoring cost | Judge cost |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for r in _json(comparison):
            lines.append(
                f"| {_model(r.get('model'))} | {_int(r.get('n'))} | {_pct(r.get('precision'))} | "
                f"{_pct(r.get('recall'))} | {_pct(r.get('f1'))} | {_int(r.get('best_threshold'))} "
                f"({_pct(r.get('best_f1'))} F1) | {_pct(r.get('faithfulness'))} | "
                f"{_usd(r.get('score_cost_usd'))} | {_usd(r.get('judge_cost_usd'))} |")
        lines.append("")
    return lines


def harness_section(results_dir: Path) -> list[str]:
    """Latest eval-harness result: accuracy per task family and judge reliability counts."""
    path = _latest(results_dir, "20*.json")
    if path is None:
        return []
    s = _json(path).get("summary") or {}
    acc = s.get("accuracy") or {}
    spend = s.get("spend_usd") or {}
    fams = sorted({f for row in acc.values() if isinstance(row, dict) for f in row}, key=lambda f: (f == "all", f))
    lines = ["### LLM judge harness", "",
             f"{_int(s.get('n_cases_per_family'))} cases per family, {_int(s.get('n_judged'))} outputs judged "
             f"by {_model(s.get('judge'))}.", "",
             "| Model | " + " | ".join(_family(f) for f in fams) + " | Cost |",
             "|---" * (len(fams) + 2) + "|"]
    for model, row in acc.items():
        row = row if isinstance(row, dict) else {}
        lines.append(f"| {_model(model)} | " + " | ".join(_pct(row.get(f)) for f in fams)
                     + f" | {_usd(spend.get(model))} |")
    lines += ["",
              "| Judge agreement | False passes | False fails | Real failures | Share missed | Judge cost |",
              "|---|---|---|---|---|---|",
              f"| {_pct(s.get('judge_agreement'))} | {_int(s.get('judge_false_pass'))} | "
              f"{_int(s.get('judge_false_fail'))} | {_int(s.get('truth_failures'))} | "
              f"{_pct(s.get('judge_missed_share'))} | {_usd(spend.get('judge'))} |", ""]
    return lines


def build_summary(reports_dir: Path | None = None, costs_path: Path | None = None,
                  evals_dir: Path | None = None, harness_dir: Path | None = None,
                  threshold: int = 50) -> str:
    """Markdown for $GITHUB_STEP_SUMMARY. A broken or unexpected file never fails the job and
    never puts file content in the output."""
    sections = []
    if reports_dir is not None:
        sections += [("Radar run", lambda: radar_section(reports_dir, threshold)),
                     ("Drafts written", lambda: drafts_section(reports_dir))]
    if costs_path is not None:
        sections.append(("Spend", lambda: costs_section(costs_path)))
    if evals_dir is not None:
        sections.append(("Evals", lambda: evals_section(evals_dir)))
    if harness_dir is not None:
        sections.append(("LLM judge harness", lambda: harness_section(harness_dir)))
    lines = ["## Run summary (counts only)", ""]
    found = False
    for title, make in sections:
        try:
            part = make()
        except Exception:  # noqa: BLE001 - the error text could quote the file, so it is not printed
            part = [f"### {title}", "", "unavailable (the file could not be read)", ""]
        found = found or bool(part)
        lines += part
    if not found:
        lines += ["Nothing to count: this run wrote no report, cost or result files.", ""]
    lines += ["Reports, drafts and eval rows stay on the runner and are not uploaded. "
              "What a lane produced is in your Notion tracker.", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="job_radar.summary", description=__doc__.splitlines()[0])
    ap.add_argument("--reports", default="reports", help="folder the lanes write reports to")
    ap.add_argument("--costs", default="costs.csv")
    ap.add_argument("--evals", default=None, help="evals/results, to include eval metrics")
    ap.add_argument("--harness", default=None, help="eval-harness/results, to include harness metrics")
    ap.add_argument("--threshold", type=int, default=50, help="fit score that counts as a match")
    a = ap.parse_args(argv)
    sys.stdout.write(build_summary(
        reports_dir=Path(a.reports),
        costs_path=Path(a.costs),
        evals_dir=Path(a.evals) if a.evals else None,
        harness_dir=Path(a.harness) if a.harness else None,
        threshold=a.threshold))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
