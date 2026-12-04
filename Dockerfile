FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false \
    DATA_DIR=/data

WORKDIR /app
COPY relay/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY relay/bridge ./bridge
# The stdlib client is served to agents at /v1/client/a2a_bridge.py
COPY client/a2a_bridge.py ./bridge/a2a_bridge.py

RUN useradd --uid 10001 --system --no-create-home --shell /usr/sbin/nologin bridge \
 && mkdir /data && chown 10001:10001 /data \
 && printf '#!/bin/sh\ncd /app && exec python -m bridge.admin "$@"\n' > /usr/local/bin/bridge-admin \
 && chmod +x /usr/local/bin/bridge-admin

USER 10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

# One worker on purpose: sqlite plus in-process long-poll wake-ups.
CMD ["uvicorn", "bridge.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header", \
     "--timeout-keep-alive", "75"]
