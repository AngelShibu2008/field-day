# Sunpocket API — FastAPI + OR-Tools + radar (ecCodes/OpenCV/pyproj).
# Build context: the REPOSITORY ROOT (the code is imported as the `backend` package).
#   Railway: leave Root Directory empty and set RAILWAY_DOCKERFILE_PATH=backend/Dockerfile
#   Local:   docker build -f backend/Dockerfile -t sunpocket-api .
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# libglib2.0-0 / libgomp1: runtime libraries of the OpenCV and OR-Tools wheels
RUN apt-get update \
    && apt-get install -y --no-install-recommends libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install -r backend/requirements.txt

COPY backend backend
COPY pytest.ini app.py ./

# Unprivileged user; /app/backend/data holds caches (mount a Railway volume there to keep them).
RUN useradd --create-home --uid 10001 app \
    && mkdir -p backend/data backend/model_artifacts \
    && chown -R app:app /app
USER app

ENV ENVIRONMENT=production \
    DATA_DIR=/app/backend/data \
    PORT=8000
EXPOSE 8000

# Migrations, then one uvicorn process (in-process locks and the background worker assume a single
# process). Proxy headers: Railway terminates TLS in front of the container.
CMD ["sh", "-c", "python -m backend.migrate && exec uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips '*'"]
