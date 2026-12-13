.PHONY: install lint format test eval calibrate gate baseline demo

PYTHON ?= python
RUFF_VERSION ?= 0.15.13

install:
	$(PYTHON) -m pip install -e ".[agentcore,dev]"

lint:
	$(PYTHON) -m ruff check finops_agent tests
	$(PYTHON) -m ruff format --check finops_agent tests

format:
	$(PYTHON) -m ruff format finops_agent tests

test:
	$(PYTHON) -m pytest -q

# Golden set, retrieval and security cases, compared question by question with
# finops_agent/evals/baselines/scripted.json. Fails on any pass -> fail.
eval:
	$(PYTHON) -m finops_agent.evals

calibrate:
	$(PYTHON) -m finops_agent.evals.calibrate_grounding
	$(PYTHON) -m finops_agent.evals.judge_report

# What CI runs, in the same order. Offline, free.
gate: lint test eval

# Accept the current results as the new baseline. Only after looking at the run.
baseline:
	@test -n "$(NOTE)" || (echo 'Say why: make baseline NOTE="..."' && exit 2)
	$(PYTHON) -m finops_agent.evals --write-baseline finops_agent/evals/baselines/scripted.json --baseline-note "$(NOTE)"

demo:
	$(PYTHON) -m finops_agent.runtime.demo
