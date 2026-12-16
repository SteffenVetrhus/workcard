# Development tasks. `make help` lists them. CI runs the same targets.
# PYTHON defaults to the project's virtual environment; CI sets PYTHON=python.

ifeq ($(OS),Windows_NT)
VENV_BIN := .venv/Scripts
else
VENV_BIN := .venv/bin
endif
PYTHON ?= $(VENV_BIN)/python
SMOKE_DIR ?= build/smoke

.DEFAULT_GOAL := help
.PHONY: help venv install lint lint-fix typecheck docs docs-check test test-slow coverage check build smoke clean

help: ## List the targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  %-12s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

venv: ## Create .venv and install Workcard in editable mode with the dev tools
	python3 -m venv .venv
	$(MAKE) install

install: ## Install Workcard in editable mode with the dev tools into $(PYTHON)
	$(PYTHON) -m pip install -q --upgrade pip
	$(PYTHON) -m pip install -q -e ".[dev]"

lint: ## Lint: errors and likely bugs, checked against the oldest supported Python
	$(PYTHON) -m ruff check .

lint-fix: ## Apply ruff's safe fixes
	$(PYTHON) -m ruff check . --fix

typecheck: ## mypy on every module not listed as known-failing in pyproject.toml (a ratchet)
	$(PYTHON) -m mypy

docs: ## Regenerate the generated reference pages (CLI, MCP tools)
	$(PYTHON) tools/gen_docs.py

docs-check: ## Fail when a generated reference page is out of date
	$(PYTHON) tools/gen_docs.py --check

test: ## The fast test suite, in parallel
	$(PYTHON) -m pytest -q -n auto

test-slow: ## The whole suite including the multi-machine integration tests
	$(PYTHON) -m pytest -q -n auto --slow

coverage: ## The fast suite with a coverage report (terminal, and coverage.xml)
	$(PYTHON) -m pytest -q -n auto --cov --cov-report=term --cov-report=xml

check: lint typecheck docs-check test ## Everything a pull request must pass

build: ## Build the sdist and wheel into dist/
	rm -rf dist
	$(PYTHON) -m build

smoke: build ## Install the built wheel into a fresh environment and run the offline demo
	rm -rf $(SMOKE_DIR)
	$(PYTHON) -m venv $(SMOKE_DIR)
	$(SMOKE_DIR)/$(notdir $(VENV_BIN))/python -m pip install -q dist/*.whl
	$(SMOKE_DIR)/$(notdir $(VENV_BIN))/work --version
	$(SMOKE_DIR)/$(notdir $(VENV_BIN))/work demo

clean: ## Remove build output and caches
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache .mypy_cache .coverage coverage.xml
