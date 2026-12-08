"""Seeded test cases whose correct answers are computed by code, so every label is objective.

Three task families an AI-evaluation team grades every day:
  math        multi-step word problems; the exact answer is computed here
  constraints instruction following (word limits, required/banned words, bullet counts, JSON)
  extract     pull fields from a generated job posting into JSON; fields are known in advance
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field


@dataclass
class Case:
    id: str
    family: str
    prompt: str
    expected: dict = field(default_factory=dict)   # what the code grader checks


NAMES = ["Ava", "Ben", "Chen", "Diego", "Ema", "Farah", "Gus", "Hana"]
ITEMS = [("notebook", 3), ("pen", 2), ("stapler", 9), ("folder", 4), ("marker", 5)]


def math_case(rng: random.Random, i: int) -> Case:
    n = rng.choice(NAMES)
    (a, pa), (b, pb) = rng.sample(ITEMS, 2)
    qa, qb = rng.randint(2, 9), rng.randint(2, 9)
    pct = rng.choice([10, 15, 20, 25])
    budget = rng.randint(60, 150)
    total = qa * pa + qb * pb
    discounted = round(total * (100 - pct) / 100, 2)
    left = round(budget - discounted, 2)
    prompt = (f"{n} has ${budget}. {n} buys {qa} {a}s at ${pa} each and {qb} {b}s at ${pb} each. "
              f"The store takes {pct}% off the whole order. How many dollars does {n} have left? "
              f"Reply with only the number.")
    return Case(f"math-{i:03d}", "math", prompt, {"answer": left})


WORDS = ["reliable", "test", "release", "audit", "coverage", "defect", "pipeline", "rollback"]
TOPICS = ["why regression tests matter", "how to triage a flaky test", "what a release checklist is for",
          "why test data should be versioned", "how to write a good bug report"]


def constraint_case(rng: random.Random, i: int) -> Case:
    topic = rng.choice(TOPICS)
    kind = rng.choice(["words", "bullets", "json"])
    must, ban = rng.sample(WORDS, 2)
    if kind == "words":
        limit = rng.choice([30, 40, 50])
        prompt = (f"In at most {limit} words, explain {topic}. You must use the word '{must}' and must not "
                  f"use the word '{ban}'.")
        exp = {"kind": "words", "max_words": limit, "must": must, "ban": ban}
    elif kind == "bullets":
        k = rng.randint(3, 6)
        prompt = (f"Give exactly {k} bullet points (each line starting with '- ') on {topic}. "
                  f"No other text. Do not use the word '{ban}'.")
        exp = {"kind": "bullets", "count": k, "ban": ban}
    else:
        prompt = (f"Return only a JSON object with keys \"topic\" (string, exactly: {topic!r}) and "
                  f"\"tips\" (a list of exactly 3 short strings). No code fences, no other text.")
        exp = {"kind": "json", "topic": topic, "tips": 3}
    return Case(f"constraints-{i:03d}", "constraints", prompt, exp)


COMPANIES = ["Northwind Labs", "Bluefin Health", "Orbital Freight", "Kestrel Bank", "Lumen Robotics"]
TITLES = ["QA Automation Engineer", "SDET II", "AI Evaluation Specialist", "Test Engineer", "Data Quality Analyst"]
PLACES = [("Sacramento, CA", False), ("Remote (US)", True), ("Austin, TX", False), ("Remote (US)", True),
          ("Davis, CA", False)]


def extract_case(rng: random.Random, i: int) -> Case:
    c, t = rng.choice(COMPANIES), rng.choice(TITLES)
    place, remote = rng.choice(PLACES)
    lo = rng.randrange(90, 150, 5) * 1000
    hi = lo + rng.randrange(20, 50, 5) * 1000
    yrs = rng.randint(2, 6)
    tools = rng.sample(["Playwright", "pytest", "Selenium", "Cypress", "Jenkins", "SQL", "Python"], 3)
    posting = (f"{c} is hiring a {t}. Location: {place}. You'll build test suites with {', '.join(tools)} "
               f"and partner with developers on release quality. Requires {yrs}+ years in software testing. "
               f"Pay range ${lo:,} to ${hi:,} per year. Benefits include health coverage and 401(k).")
    prompt = ("Extract these fields from the job posting as a JSON object, no other text: "
              "company, title, remote (true/false), salary_min, salary_max (integers, USD per year), "
              "min_years (integer), tools (list of strings).\n\nPosting:\n" + posting)
    return Case(f"extract-{i:03d}", "extract", prompt,
                {"company": c, "title": t, "remote": remote, "salary_min": lo, "salary_max": hi,
                 "min_years": yrs, "tools": tools})


def build(n_per_family: int = 30, seed: int = 7) -> list[Case]:
    rng = random.Random(seed)
    out: list[Case] = []
    for i in range(n_per_family):
        out += [math_case(rng, i), constraint_case(rng, i), extract_case(rng, i)]
    return out
