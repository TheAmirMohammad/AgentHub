.PHONY: install test lint type eval bench up openapi
install: ; uv sync
test: ; uv run pytest -q
lint: ; uv run ruff check .
type: ; uv run mypy agenthub
eval: ; uv run agenthub eval
bench: ; uv run python benchmarks/bench.py
openapi: ; uv run agenthub openapi
up: ; docker compose up --build
