.PHONY: venv install setup dev test lint typecheck migrate clean

# Every command below runs inside the project virtualenv, so nothing needs activating first.
# Create it with `make venv`, or `make install` to create it and install dependencies.
# Python 3.12 per the TRD; override with e.g. `make venv PYTHON_VERSION=3.13`
# or `make venv BASE_PYTHON=python`.
VENV := .venv
PYTHON_VERSION ?= 3.12

ifeq ($(OS),Windows_NT)
    BASE_PYTHON ?= py -$(PYTHON_VERSION)
    PYTHON := $(VENV)\Scripts\python.exe
else
    BASE_PYTHON ?= python$(PYTHON_VERSION)
    PYTHON := $(VENV)/bin/python
endif

venv: $(VENV)/pyvenv.cfg

$(VENV)/pyvenv.cfg:
	$(BASE_PYTHON) -m venv $(VENV)
	$(PYTHON) -m pip install --upgrade pip

install: venv
	$(PYTHON) -m pip install -r requirements.txt

setup: venv
	$(PYTHON) -m pip install -e .

dev:
	$(PYTHON) -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

test:
	$(PYTHON) -m pytest tests -v

lint:
	$(PYTHON) -m ruff check .

typecheck:
	$(PYTHON) -m mypy app

migrate:
	$(PYTHON) -m alembic upgrade head

clean:
	python -c "import pathlib, shutil; [shutil.rmtree(p) for p in pathlib.Path('.').rglob('__pycache__')]"
	python -c "import pathlib, shutil; [shutil.rmtree(p) for p in pathlib.Path('.').rglob('.pytest_cache')]"
	python -c "import pathlib, shutil; [shutil.rmtree(p) for p in pathlib.Path('.').rglob('.mypy_cache')]"
	python -c "import pathlib, shutil; [shutil.rmtree(p) for p in pathlib.Path('.').rglob('.ruff_cache')]"
