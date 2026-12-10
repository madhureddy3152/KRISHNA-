FROM python:3.11-slim

WORKDIR /app

# Create non-root runtime user and writable uploads directory
RUN groupadd --system appuser && useradd --system --gid appuser --no-create-home appuser \
    && mkdir -p /app/uploads && chown -R appuser:appuser /app

# Install system & Python dependencies in a single layer to keep image size small
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y --auto-remove gcc \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Copy application source code explicitly (avoid copying secrets or dev artifacts)
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser migrations ./migrations
COPY --chown=appuser:appuser alembic.ini ./
COPY --chown=appuser:appuser alembic ./alembic
COPY --chown=appuser:appuser sync_db.py ./

USER appuser

# Expose FastAPI default port
EXPOSE 8000

# Start Uvicorn ASGI server
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
