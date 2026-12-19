FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=7860 \
    MAGNET_BASE_DIR=/app \
    MAGNET_DATA_DIR=/data \
    BT_PORT=6881 \
    HOME=/home/appuser

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY frontend ./frontend
COPY scripts ./scripts

RUN useradd -m -u 1000 appuser \
    && mkdir -p /data /app/logs \
    && chown -R appuser:appuser /app /data

USER appuser
EXPOSE 7860

CMD ["python", "scripts/serve.py"]