# Results (2026-12-08_2306)

30 cases per family · judge: claude-opus-5-5 · 265 outputs judged

## Accuracy by code grader (ground truth)

| Model | constraints | extract | math | all | cost |
|---|---|---|---|---|---|
| claude-haiku-5-5 | 97% | 100% | 90% | 96% | $0.03 |
| claude-sonnet-5-5 | 97% | 100% | 0% | 66% | $0.09 |
| claude-opus-5-5 | 100% | 40% | 100% | 80% | $0.16 |

## How good is the LLM judge?

- Agrees with the code grader on **99%** of outputs
- False passes (judge said pass, answer was wrong): **1** — it missed 2% of real failures
- False fails (judge rejected a correct answer): **2**
- By family: constraints 98%, extract 99%, math 100%
- Judge cost: $0.68

### What the judge let through

- `extract-003` (claude-opus-5-5): truth says *code fences around JSON*; judge said *All seven fields are correct: remote is reasonably false, salaries and years are integers, and the tools are listed; the code fence is only formatting, not extra prose.*
