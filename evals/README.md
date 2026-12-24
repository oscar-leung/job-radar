# Evals

Everything here runs with `pytest`. Offline tests run on every push; live evals are opt-in
because they spend API credit.

| File | What it checks | Network |
|---|---|---|
| `test_unit.py`, `test_profile.py`, `test_inbox_*.py`, `test_maintenance.py`, `test_web_watch.py` | Parsing, filters, cost math, Notion mapping, metrics, lanes | None |
| `test_ingest_offline.py` | Job-board fetchers against the synthetic responses in `fixtures/`: field mapping, 404, 500, timeout, non-JSON body, Workday paging and 429 backoff | None |
| `test_summary.py` | The run summary published on the GitHub job page holds counts only | None |
| `test_workflows.py` | Workflows use only the actions, inputs, shell lines and env names on its allow list, so no step can upload, cache, publish or print run files without a reviewed edit | None |
| `test_log_privacy.py` | With `GITHUB_ACTIONS` set, the lanes log counts only: fake employers, roles, links, email subjects and error text must not reach stdout, stderr or a log record. Also reads the source: every value given to a log or print call is on a reviewed list or wrapped in `privacy.ref` / `privacy.why` | None |
| `test_live_eval.py` | Precision and recall of the scorer against your hand labels | Claude API |
| `compare_models.py` | Several models on the same labels, plus a bullet-faithfulness judge | Claude API |

```bash
pytest -q                                  # offline only (the default)
pytest -q --cov=job_radar                  # with line coverage
pytest -m live evals/test_live_eval.py     # spends credit; needs ANTHROPIC_API_KEY, a resume and labels
```

Offline tests cannot reach the network: `conftest.py` blocks every socket connection and fails
the test that tried, even if the code under test swallowed the error.

## Labeling postings

The live eval needs `evals/labels.jsonl`, your own verdict on real postings. It is gitignored
and must stay out of the repo.

```bash
python evals/label_helper.py --n 50                 # pulls postings from the boards in config/companies.yaml
python evals/label_helper.py --n 20 --no-prefilter  # also titles the keyword filter would drop (harder negatives)
```

Keys: `g` good (you would apply), `b` bad, `s` skip, `q` quit. Labeling makes no model calls.
Aim for a mix, about 20 good and 30 bad, and include near-misses. Postings already labeled are
not shown again.

Each line is one posting plus `"label": "good"` or `"bad"`; see `labels.example.jsonl` for the
shape. An optional `"lane"` records which lane you would file it under. A line may also be
compact, `{"external_id": ..., "label": ..., "lane": ...}`, in which case it is joined to
`postings_snapshot.jsonl` by `external_id`.

In GitHub Actions the labels come from the `LABELS_JSONL` secret. The Live eval workflow prints
sample size, confusion counts, precision, recall and F1 on the job page and uploads nothing:
result rows contain your labels.
