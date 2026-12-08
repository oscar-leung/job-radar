"""Code graders: the ground truth. Each returns (passed, reason)."""
from __future__ import annotations

import json
import re


def _json(text: str):
    """Strict: the whole answer must be the JSON object. Code fences or prose count as extra text."""
    t = text.strip()
    if t.startswith("```"):
        raise ValueError("code fences")
    return json.loads(t)


def grade_math(out: str, exp: dict) -> tuple[bool, str]:
    t = out.strip().rstrip(".")
    if not re.fullmatch(r"\$?-?\d[\d,]*(\.\d+)?", t):
        return False, "not only the number (instructions asked for the number alone)"
    nums = re.findall(r"-?\d[\d,]*\.?\d*", t.replace("$", ""))
    try:
        got = float(nums[-1].replace(",", ""))
    except ValueError:
        return False, "unparseable number"
    ok = abs(got - exp["answer"]) < 0.011
    return ok, "correct" if ok else f"got {got}, expected {exp['answer']}"


def grade_constraints(out: str, exp: dict) -> tuple[bool, str]:
    text = out.strip()
    low = text.lower()
    if exp["kind"] == "json":
        try:
            d = _json(text)
        except ValueError:
            return False, "not valid JSON"
        if text.startswith("```"):
            return False, "used code fences"
        if d.get("topic") != exp["topic"]:
            return False, "topic not exact"
        if not (isinstance(d.get("tips"), list) and len(d["tips"]) == exp["tips"]):
            return False, "tips count wrong"
        return True, "ok"
    if re.search(rf"\b{re.escape(exp['ban'])}\b", low):
        return False, f"used banned word '{exp['ban']}'"
    if exp["kind"] == "words":
        n = len(re.findall(r"\b[\w'-]+\b", text))
        if n > exp["max_words"]:
            return False, f"{n} words > {exp['max_words']}"
        if not re.search(rf"\b{re.escape(exp['must'])}\b", low):
            return False, f"missing required word '{exp['must']}'"
        return True, "ok"
    lines = [l for l in text.splitlines() if l.strip()]
    if any(not l.lstrip().startswith("- ") for l in lines):
        return False, "has non-bullet text"
    if len(lines) != exp["count"]:
        return False, f"{len(lines)} bullets, expected {exp['count']}"
    return True, "ok"


def grade_extract(out: str, exp: dict) -> tuple[bool, str]:
    try:
        d = _json(out)
    except ValueError as e:
        return False, "code fences around JSON" if "fences" in str(e) else "not valid JSON"
    for k in ("company", "title", "remote", "salary_min", "salary_max", "min_years"):
        if d.get(k) != exp[k]:
            return False, f"{k}: got {d.get(k)!r}, expected {exp[k]!r}"
    got = {str(t).lower() for t in d.get("tools") or []}
    if got != {t.lower() for t in exp["tools"]}:
        return False, f"tools: got {sorted(got)}"
    return True, "ok"


GRADERS = {"math": grade_math, "constraints": grade_constraints, "extract": grade_extract}


def grade(family: str, out: str, exp: dict) -> tuple[bool, str]:
    return GRADERS[family](out, exp)
