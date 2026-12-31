# Local verification for the connector SDK. Each target wraps the real command, nothing more.
# Without make (for example in PowerShell), run the commands under each target directly.

PYTHON ?= python
VENV   := .venv
ifeq ($(OS),Windows_NT)
  VPY := $(VENV)\Scripts\python.exe
else
  VPY := $(VENV)/bin/python
endif

.PHONY: venv install lint format typecheck test check clean

venv:
	$(PYTHON) -m venv $(VENV)

install: venv
	$(VPY) -m pip install --upgrade pip
	$(VPY) -m pip install -e ".[dev]"

lint:
	$(VPY) -m ruff check src tests
	$(VPY) -m ruff format --check src tests

format:
	$(VPY) -m ruff format src tests

typecheck:
	$(VPY) -m mypy

test:
	$(VPY) -m pytest --cov

# Everything CI will run, in the same order.
check: lint typecheck test

clean:
	$(PYTHON) -c "import pathlib, shutil; [shutil.rmtree(p, ignore_errors=True) for p in pathlib.Path('.').rglob('__pycache__')]"
