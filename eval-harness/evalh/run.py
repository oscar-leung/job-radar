"""Run models on the cases, grade with code (truth) and with an LLM judge, report both.

  python -m evalh.run --models claude-haiku-5-5 claude-sonnet-5-5 claude-opus-5-5 --n 30

Uses the Message Batches API (half price). Writes results/<stamp>.json and results/REPORT.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import time
from pathlib import Path

import anthropic

from .cases import build
from .graders import grade

# USD per million tokens (input, output), batch = half
PRICES = {"claude-haiku-5-5": (1, 5), "claude-sonnet-5-5": (3, 15), "claude-opus-5-5": (5, 25)}

JUDGE_SYSTEM = """You grade one AI answer against the user's instructions. Pass only if the answer
fully and exactly does what was asked: correct result, every stated constraint met (length,
required and banned words, count, format), nothing extra that the instructions forbid.
Check carefully; do the arithmetic and count words or items yourself. Reply with JSON only:
{"pass": true or false, "reason": "<one short sentence>"}"""


def cost(model: str, usage) -> float:
    i, o = PRICES.get(model, (5, 25))
    return (usage.input_tokens * i + usage.output_tokens * o) / 1e6 / 2  # batch discount


def batch(client, reqs):
    b = client.messages.batches.create(requests=reqs)
    print(f"batch {b.id}: {len(reqs)} requests")
    while client.messages.batches.retrieve(b.id).processing_status != "ended":
        time.sleep(15)
    return {r.custom_id: r.result for r in client.messages.batches.results(b.id)}


def text_of(msg) -> str:
    return "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=list(PRICES))
    ap.add_argument("--judge", default="claude-opus-5-5")
    ap.add_argument("--n", type=int, default=30, help="cases per task family")
    ap.add_argument("--out", default="results")
    a = ap.parse_args()

    client = anthropic.Anthropic()
    cases = {c.id: c for c in build(a.n)}
    spend: dict[str, float] = {}

    reqs = [{"custom_id": f"{m.replace('.', '_')}__{cid}", "params": {
        "model": m, "max_tokens": 600, "messages": [{"role": "user", "content": c.prompt}]}}
        for m in a.models for cid, c in cases.items()]
    answers = {}
    for k, res in batch(client, reqs).items():
        m, cid = k.split("__", 1)
        m = next(x for x in a.models if x.replace(".", "_") == m)
        if res.type == "succeeded":
            answers[(m, cid)] = text_of(res.message)
            spend[m] = spend.get(m, 0) + cost(m, res.message.usage)

    jreqs = [{"custom_id": f"j{i}", "params": {
        "model": a.judge, "max_tokens": 1200, "system": JUDGE_SYSTEM,
        "messages": [{"role": "user", "content": f"<instructions>\n{cases[cid].prompt}\n</instructions>\n\n"
                                                 f"<answer>\n{out}\n</answer>"}]}}
        for i, ((m, cid), out) in enumerate(answers.items())]
    keys = list(answers)
    verdicts = {}
    for k, res in batch(client, jreqs).items():
        if res.type != "succeeded":
            continue
        spend["judge"] = spend.get("judge", 0) + cost(a.judge, res.message.usage)
        v = parse_verdict(text_of(res.message))
        if v is not None:
            verdicts[keys[int(k[1:])]] = v

    rows = []
    for (m, cid), out in answers.items():
        ok, why = grade(cases[cid].family, out, cases[cid].expected)
        j = verdicts.get((m, cid))
        rows.append({"model": m, "case": cid, "family": cases[cid].family, "truth_pass": ok,
                     "truth_reason": why, "judge_pass": None if j is None else bool(j.get("pass")),
                     "judge_reason": None if j is None else j.get("reason"), "output": out})

    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    out_dir = Path(a.out)
    out_dir.mkdir(exist_ok=True)
    summary = summarize(rows, spend, a)
    (out_dir / f"{stamp}.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=1))
    (out_dir / "REPORT.md").write_text(report(summary, stamp))
    print(report(summary, stamp))


def parse_verdict(text: str) -> dict | None:
    """The judge's {"pass": ..., "reason": ...}, wherever it sits in the reply (fences, prose)."""
    for m in re.finditer(r"\{[^{}]*\}", text, re.S):
        try:
            d = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(d.get("pass"), bool):
            return d
    m = re.search(r'"?pass"?\s*[:=]\s*(true|false)', text, re.I)
    return {"pass": m.group(1).lower() == "true", "reason": text.strip()[:200]} if m else None


def summarize(rows, spend, a) -> dict:
    fams = sorted({r["family"] for r in rows})
    acc = {m: {f: _rate([r["truth_pass"] for r in rows if r["model"] == m and r["family"] == f]) for f in fams}
           | {"all": _rate([r["truth_pass"] for r in rows if r["model"] == m])} for m in a.models}
    judged = [r for r in rows if r["judge_pass"] is not None]
    agree = _rate([r["judge_pass"] == r["truth_pass"] for r in judged])
    fp = [r for r in judged if r["judge_pass"] and not r["truth_pass"]]
    fn = [r for r in judged if not r["judge_pass"] and r["truth_pass"]]
    fails = sum(not r["truth_pass"] for r in judged)
    by_fam = {f: _rate([r["judge_pass"] == r["truth_pass"] for r in judged if r["family"] == f]) for f in fams}
    return {"n_cases_per_family": a.n, "models": a.models, "judge": a.judge, "accuracy": acc,
            "judge_agreement": agree, "judge_agreement_by_family": by_fam,
            "judge_false_pass": len(fp), "judge_false_fail": len(fn), "truth_failures": fails,
            "judge_missed_share": round(len(fp) / fails, 3) if fails else None,
            "false_pass_examples": [{k: r[k] for k in ("model", "case", "truth_reason", "judge_reason")} for r in fp[:8]],
            "spend_usd": {k: round(v, 4) for k, v in spend.items()},
            "n_judged": len(judged)}


def _rate(xs):
    return round(sum(xs) / len(xs), 3) if xs else None


def report(s, stamp) -> str:
    fams = list(next(iter(s["accuracy"].values())).keys())
    lines = [f"# Results ({stamp})", "",
             f"{s['n_cases_per_family']} cases per family · judge: {s['judge']} · {s['n_judged']} outputs judged", "",
             "## Accuracy by code grader (ground truth)", "",
             "| Model | " + " | ".join(fams) + " | cost |", "|---" * (len(fams) + 2) + "|"]
    for m, acc in s["accuracy"].items():
        lines.append(f"| {m} | " + " | ".join(f"{acc[f]:.0%}" if acc[f] is not None else "-" for f in fams)
                     + f" | ${s['spend_usd'].get(m, 0):.2f} |")
    lines += ["", "## How good is the LLM judge?", "",
              f"- Agrees with the code grader on **{s['judge_agreement']:.0%}** of outputs",
              f"- False passes (judge said pass, answer was wrong): **{s['judge_false_pass']}**"
              f" — it missed {s['judge_missed_share']:.0%} of real failures" if s["judge_missed_share"] is not None
              else f"- False passes: {s['judge_false_pass']}",
              f"- False fails (judge rejected a correct answer): **{s['judge_false_fail']}**",
              "- By family: " + ", ".join(f"{f} {v:.0%}" for f, v in s["judge_agreement_by_family"].items() if v is not None),
              f"- Judge cost: ${s['spend_usd'].get('judge', 0):.2f}", ""]
    if s["false_pass_examples"]:
        lines += ["### What the judge let through", ""]
        lines += [f"- `{e['case']}` ({e['model']}): truth says *{e['truth_reason']}*; judge said *{e['judge_reason']}*"
                  for e in s["false_pass_examples"]]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
