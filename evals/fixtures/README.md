# Test fixtures

Synthetic responses in the shape each public job-board API returns (Greenhouse, Lever, Ashby,
Workday). Company names, ids and URLs are made up. The offline tests feed these to the fetchers
through a fake `requests`; no test opens a network connection (`evals/conftest.py` blocks it).
