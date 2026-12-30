FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app PYTHONHOME=/usr/local
COPY demo/agent_app/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /opt/runtime-agent \
    && cp /usr/local/bin/python3.12 /opt/runtime-agent/python3.12
COPY demo/agent_app ./agent_app
RUN mkdir -p /tmp/runtime-visibility-agent \
    && cp agent_app/fixtures/incident.txt /tmp/runtime-visibility-agent/incident.txt \
    && cp agent_app/fixtures/customer-history.txt /tmp/runtime-visibility-agent/customer-history.txt \
    && cp agent_app/fixtures/customer-suspicious.txt /tmp/runtime-visibility-agent/customer-suspicious.txt \
    && printf 'synthetic fixture, no credentials\n' > /tmp/runtime-visibility-agent/fake-secret.txt \
    && chown -R 10001:10001 /tmp/runtime-visibility-agent
USER 10001:10001
ENTRYPOINT ["/opt/runtime-agent/python3.12", "-m", "agent_app.main"]
