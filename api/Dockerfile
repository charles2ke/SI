FROM python:3.15-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
# Compile bytecode at build time so read-only containers start without writing caches.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY api /app/api
COPY worker /app/worker
RUN uv sync --project api --frozen --no-dev && python -m compileall -q /app/api/si /app/worker
ENV PATH="/app/api/.venv/bin:$PATH" PYTHONPATH="/app/api:/app"
RUN useradd --create-home si && chown -R si:si /app
USER si
EXPOSE 8000
CMD ["sh", "-c", "alembic -c api/alembic.ini upgrade head && uvicorn si.main:app --host 0.0.0.0 --port 8000 --no-server-header"]
