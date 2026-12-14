FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir docker==7.1.0
COPY src/discovery/docker_discovery.py ./docker_discovery.py
CMD ["python", "docker_discovery.py"]
