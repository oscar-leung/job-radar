# Local shortcuts. Everything here is offline: no model calls, no job-board requests, no Notion.
PY ?= .venv/bin/python

.PHONY: venv test cov summary

venv:            ## create .venv and install the package with dev tools
	python3 -m venv .venv
	$(PY) -m pip install -e ".[dev]"

test:            ## offline tests (the default; live evals are opt-in)
	$(PY) -m pytest -q

cov:             ## offline tests with line coverage
	$(PY) -m pytest -q --cov=job_radar --cov-report=term-missing

summary:         ## the counts-only summary the workflows publish, for the files in this folder
	$(PY) -m job_radar.summary --evals evals/results --harness eval-harness/results
