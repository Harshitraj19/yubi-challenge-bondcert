# syntax=docker/dockerfile:1
# Runtime image: python 3.13, hash-pinned dependencies only (pip refuses anything not in the lock).
FROM python:3.13-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.lock ./
RUN pip install --require-hashes --no-deps -r requirements.lock
COPY src ./src
RUN useradd --system --uid 10001 bondcert
USER bondcert
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=2)" || exit 1
# `demo --serve` prices the sample portfolio, runs the oracle audit and a benchmark (seconds), then serves the dashboard.
CMD ["python", "-m", "bondcert", "demo", "--serve", "--host", "0.0.0.0", "--port", "8000"]

# Test image: `docker build --target test .` runs the whole suite as part of the build.
FROM runtime AS test
USER root
COPY requirements-dev.lock ./
RUN pip install --require-hashes --no-deps -r requirements-dev.lock
COPY pyproject.toml README.md ./
COPY tests ./tests
ENV HYPOTHESIS_PROFILE=ci
RUN python -m pytest -q
