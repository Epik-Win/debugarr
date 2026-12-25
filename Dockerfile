FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY debugarr /app/debugarr

EXPOSE 8095

HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=3 \
    CMD ["python", "-m", "debugarr", "--healthcheck"]

# Starts as root to take over the data directory, then runs as PUID:PGID (1000:1000).
ENTRYPOINT ["python", "-u", "-m", "debugarr"]
