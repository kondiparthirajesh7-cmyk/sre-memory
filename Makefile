.PHONY: setup dev test seed reset eval

PYTHON := .venv/bin/python
UVICORN := .venv/bin/uvicorn
PYTEST := .venv/bin/pytest
RUFF := .venv/bin/ruff
MYPY := .venv/bin/mypy

ifeq ($(OS),Windows_NT)
	PYTHON := .venv/Scripts/python.exe
	UVICORN := .venv/Scripts/uvicorn.exe
	PYTEST := .venv/Scripts/pytest.exe
	RUFF := .venv/Scripts/ruff.exe
	MYPY := .venv/Scripts/mypy.exe
endif

setup:
	python -m venv .venv
	$(PYTHON) -m pip install -r backend/requirements-dev.txt
	cd frontend && npm ci

dev:
	@echo "Start backend:  $(UVICORN) sre_memory.main:app --app-dir backend/src --reload --port 8000"
	@echo "Start frontend: cd frontend && npm run dev"

test:
	$(RUFF) check backend tests
	$(RUFF) format --check backend tests
	$(MYPY) backend/src tests
	$(PYTEST)
	cd frontend && npm run lint && npm run typecheck && npm run build

seed:
	PYTHONPATH=backend/src $(PYTHON) -m sre_memory.seed_cli seed

reset:
	PYTHONPATH=backend/src $(PYTHON) -m sre_memory.seed_cli reset

eval:
	PYTHONPATH=backend/src $(PYTHON) -m sre_memory.eval_runner
