# ============================================================
# AutoJobApplication Backend — Multi-stage Dockerfile
# ============================================================
# Stage 1 (builder): install all Python dependencies into a venv
# Stage 2 (runtime): copy only the venv + app source, run as non-root

# -----------------------------------------------------------
# Stage 1 — builder
# -----------------------------------------------------------
FROM python:3.12-slim AS builder

WORKDIR /build

# Install build tools needed for psycopg2, argon2, cryptography
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    libffi-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Create a virtual environment
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

# Install Playwright browser binaries to a neutral path (not /root/.cache)
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN playwright install chromium \
 && playwright install-deps chromium


# -----------------------------------------------------------
# Stage 2 — runtime
# -----------------------------------------------------------
FROM python:3.12-slim AS runtime

# Copy venv and browsers early so playwright install-deps can run
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/ms-playwright /opt/ms-playwright

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FLASK_ENV=production \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

# Install runtime libs: psycopg2/crypto deps + ALL Playwright Chromium deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libffi8 \
    libssl3 \
    && playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy application source
COPY . .

# Create a non-root user and hand over ownership
RUN groupadd --gid 1001 appgroup \
 && useradd --uid 1001 --gid appgroup --shell /bin/bash --create-home appuser \
 && chown -R appuser:appgroup /app

USER appuser

# Expose the API port
EXPOSE 5000

# Health-check: verify the /api/v1/auth/me endpoint responds (401 is acceptable)
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:5000/api/v1/auth/me')" || exit 1

# Default command: Gunicorn production WSGI server
CMD ["gunicorn", \
     "--bind", "0.0.0.0:5000", \
     "--workers", "4", \
     "--worker-class", "sync", \
     "--timeout", "120", \
     "--access-logfile", "-", \
     "--error-logfile", "-", \
     "wsgi:app"]
