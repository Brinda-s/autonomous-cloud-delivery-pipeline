# Packages a trained, quality-gated model artifact with its serving API.
# The artifact is produced by the pipeline's train step (`make train`), not inside
# the build, so the exact bytes that passed the quality gate are what ship.
FROM python:3.11-slim

ARG MODEL_ARTIFACTS=artifacts
ARG APP_VERSION=dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MODEL_DIR=/app/artifacts \
    APP_VERSION=${APP_VERSION}

# Pull in OS security fixes released since the base image was published.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app
WORKDIR /app

COPY requirements.txt .
# Packaging tools aren't needed at runtime; removing them drops their CVEs from the image.
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y setuptools wheel

COPY app/ app/
COPY ${MODEL_ARTIFACTS}/ artifacts/

LABEL org.opencontainers.image.title="iris-classifier" \
      org.opencontainers.image.version="${APP_VERSION}"

USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health/ready')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
