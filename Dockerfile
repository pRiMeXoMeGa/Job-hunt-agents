# Works on amd64 (your computer) and arm64 (Oracle Ampere, Apple Silicon).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY pyproject.toml README.md ./
COPY app ./app
# Playwright's bundled Node driver needs libatomic1, which the slim image lacks.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
# The [browser] extra adds Playwright; then install headless Chromium and the system libraries it needs.
RUN pip install --upgrade pip && pip install ".[browser]" \
    && python -m playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*

# Run as a non-root user
RUN useradd --create-home bot
USER bot

CMD ["python", "-m", "app.main"]
