# Moto Pack Studio - conversion service + PWA front-end.
# Runs on any Docker host: laptop, VPS, Render, Railway, Fly.io, Koyeb, HF Spaces ...
FROM python:3.12-slim

ENV JAVA_HOME=/usr/lib/jvm/default-jre \
    MOTO_TOOLS_DIR=/app/tools \
    MOTO_JOBS_DIR=/data/jobs \
    PORT=8000 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends default-jre-headless curl util-linux \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py converter.py ./
COPY static ./static
COPY tools ./tools
COPY signing ./signing

# non-root (some hosts require it), /data holds the job work dirs
RUN useradd -u 1000 -m moto && mkdir -p /data/jobs && chown -R moto:moto /app /data
USER moto

VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=20s CMD curl -fsS "http://localhost:${PORT:-8000}/api/health" || exit 1
CMD ["python", "server.py"]
