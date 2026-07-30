FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml README.md ./
COPY agenthub ./agenthub
RUN uv pip install --system --no-cache .
COPY migrations ./migrations
COPY evals ./evals
EXPOSE 8000 9100
CMD ["agenthub", "serve"]
