# AgentGate gateway image: non-root, no build tools at runtime, healthchecked.
FROM python:3.12-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --wheel-dir /wheels .

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AGENTGATE_CONFIG=/config/agentgate.yaml
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels \
    && useradd --create-home --uid 10001 agentgate \
    && mkdir -p /data /config && chown agentgate /data
COPY config/docker.yaml /config/agentgate.yaml

USER agentgate
WORKDIR /home/agentgate
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status != 200)"]

# Seed demo traces into an empty DB (no-op otherwise), then serve.
CMD ["sh", "-c", "agentgate seed --config \"$AGENTGATE_CONFIG\" && exec agentgate serve --host 0.0.0.0 --port 8080 --config \"$AGENTGATE_CONFIG\""]
