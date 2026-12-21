FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data/processed

COPY api/requirements.txt ./api/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt

COPY api ./api
COPY pipeline ./pipeline
COPY data/processed ./data/processed
# Sanctions screening in /api/v1 ingestion: the library, its config and the committed snapshot.
COPY aml_sanctions ./aml_sanctions
COPY config/sanctions.yml ./config/sanctions.yml
COPY data/sanctions/entries.parquet data/sanctions/manifest.json ./data/sanctions/

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
