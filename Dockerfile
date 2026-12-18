# Stub: finalised in Phase 5.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --create-home --uid 10001 agentgate \
    && mkdir -p /data && chown agentgate /data

USER agentgate
VOLUME ["/data"]
EXPOSE 8080

CMD ["uvicorn", "agentgate.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
