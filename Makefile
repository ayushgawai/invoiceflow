BIN ?= .venv/bin
export PYTHONPATH := src

.PHONY: install lint format typecheck test check migrate run seed up down clean

install:
	$(BIN)/pip install -e ".[dev]"

lint:
	$(BIN)/ruff check .
	$(BIN)/ruff format --check .

format:
	$(BIN)/ruff check --fix .
	$(BIN)/ruff format .

typecheck:
	$(BIN)/mypy

test:
	$(BIN)/pytest

check: lint typecheck test

migrate:
	$(BIN)/alembic upgrade head

run: migrate
	$(BIN)/uvicorn --factory invoiceflow.api:create_app --reload

seed: migrate
	$(BIN)/python -m invoiceflow.cli seed-demo

up:
	docker compose up --build

down:
	docker compose down -v

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis .coverage htmlcov invoiceflow.db
