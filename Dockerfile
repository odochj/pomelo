FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.8.0 /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# dependencies first, so source edits do not reinstall them
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-cache

COPY home_api ./home_api

RUN useradd --system --uid 10001 --no-create-home app
USER app

EXPOSE 8000

# urlopen raises, so exits non-zero, on a refused connection or a non-2xx status
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=8)"]

CMD ["uvicorn", "home_api.app:app", "--host", "0.0.0.0", "--port", "8000"]
