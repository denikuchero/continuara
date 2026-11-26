FROM python:3.12-slim AS base
WORKDIR /app
FROM base AS test
RUN apt-get update && apt-get install -y --no-install-recommends curl git
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
COPY tests ./tests
COPY scripts ./scripts
COPY docs ./docs
COPY continuity-bench ./continuity-bench
RUN pip install --no-cache-dir ".[test]" && pytest -q
FROM node:22-alpine AS js-check
WORKDIR /app
COPY src/codex_memory_hub/static ./static
RUN node --check static/app.js && node --check static/native-workspace.js && node --check static/pricing.js
FROM base AS runtime
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY docs ./docs
COPY src ./src
COPY scripts/verify-postgres-rls.py ./scripts/verify-postgres-rls.py
RUN pip install --no-cache-dir . && python -m pip uninstall --yes pip
RUN useradd --system --uid 10001 --create-home cmh
USER cmh
ENV CMH_HOST=0.0.0.0 CMH_PORT=8765 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8765
CMD ["continuara", "serve"]
