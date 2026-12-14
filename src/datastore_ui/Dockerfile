FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
COPY requirements-datastore.txt ./
COPY src/datastore_ui/requirements.txt ./src/datastore_ui/requirements.txt
RUN pip install --no-cache-dir -r src/datastore_ui/requirements.txt
COPY src/ingestion ./src/ingestion
COPY scripts/retain_events.py ./scripts/
COPY src/datastore_ui ./src/datastore_ui

EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=2)"
CMD ["python", "-m", "streamlit", "run", "src/datastore_ui/app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--browser.gatherUsageStats=false", "--server.fileWatcherType=none"]
