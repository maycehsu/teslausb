FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        openssh-server \
        rsync \
        curl \
        gosu \
        ffmpeg \
        procps \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app/ /app/app/
COPY bin/ /app/bin/
COPY entrypoint.sh /app/entrypoint.sh

RUN chmod +x /app/entrypoint.sh /app/bin/rsync-wrap.sh

EXPOSE 8897 2223

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${WEB_PORT:-8897}/api/v1/health" >/dev/null || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
