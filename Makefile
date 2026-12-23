SHELL := /usr/bin/env bash
VENV ?= .venv
PY := $(VENV)/bin/python
PIP := $(VENV)/bin/pip
RUFF := $(VENV)/bin/ruff
MYPY := $(VENV)/bin/mypy

.PHONY: help venv install run test lint web-lint e2e typecheck fmt bench up down logs clean

help:
	@echo "make install   — создать .venv, поставить Python/JS зависимости"
	@echo "make run       — запустить сервер на 127.0.0.1:8000"
	@echo "make test      — pytest с покрытием"
	@echo "make lint      — ruff (check + format --check) + mypy + web-lint"
	@echo "make e2e       — Playwright e2e: временный FastAPI (OpenCV) + headless Chrome"
	@echo "make fmt       — автоисправления ruff"
	@echo "make bench     — бенчмарк compose 4096x2731 (время и пик RSS)"
	@echo "make up/down   — docker compose up -d --build / down"

venv:
	python3 -m venv $(VENV)

install: venv
	$(PIP) install --upgrade pip
	$(PIP) install -r server/requirements-dev.txt
	npm ci

run:
	$(PY) -m uvicorn server.main:app --host 127.0.0.1 --port 8000 --reload

test:
	$(PY) -m pytest -q --cov=server --cov-report=term-missing

lint:
	$(RUFF) check server tests scripts
	$(RUFF) format --check server tests scripts
	$(MYPY) server
	$(MAKE) web-lint

web-lint:
	npm run -s check
	npm run -s lint

e2e:
	npm run -s e2e

typecheck:
	$(MYPY) server

fmt:
	$(RUFF) check --fix server tests scripts
	$(RUFF) format server tests scripts

bench:
	$(PY) scripts/bench_compose.py

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f studio

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache .coverage htmlcov
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
