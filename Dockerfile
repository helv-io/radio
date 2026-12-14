# radio.helv.io orchestrator: player UI + API + Maestro scheduling + media files.
# Capability workers (github.com/helv-io/radio-worker) run on the GPU hosts, not in this image.
# Python 3.15 is the current stable line. CPython has no separate LTS; 3.16 is still alpha.
FROM python:3.15.3-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    RADIO_DATA=/data TZ=America/New_York

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app

RUN useradd --uid 1000 --create-home radio && mkdir -p /data && chown radio:radio /data
USER radio
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
