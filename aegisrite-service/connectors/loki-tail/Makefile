# Local verification for the loki-tail connector. Without make, run the commands under each target directly.

PYTHON ?= python
VENV   := .venv
ifeq ($(OS),Windows_NT)
  VPY := $(VENV)\Scripts\python.exe
else
  VPY := $(VENV)/bin/python
endif

.PHONY: venv install lint format typecheck test integration check clean

venv:
	$(PYTHON) -m venv $(VENV)

# The SDK is installed from this repository first, then the connector.
install: venv
	$(VPY) -m pip install --upgrade pip
	$(VPY) -m pip install -e ../../sdk/connector
	$(VPY) -m pip install -e ".[dev]"

lint:
	$(VPY) -m ruff check src tests examples
	$(VPY) -m ruff format --check src tests examples

format:
	$(VPY) -m ruff format src tests examples

typecheck:
	$(VPY) -m mypy

# Unit tests only; the integration tests skip themselves without AEGIS_TEST_LOKI_URL.
test:
	$(VPY) -m pytest --cov

# Needs AEGIS_TEST_LOKI_URL (and optionally AEGIS_TEST_LOKI_AUTH_URL); see README.md.
integration:
	$(VPY) -m pytest -m integration -v

check: lint typecheck test

clean:
	$(PYTHON) -c "import pathlib, shutil; [shutil.rmtree(p, ignore_errors=True) for p in pathlib.Path('.').rglob('__pycache__')]"
