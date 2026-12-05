# Conduence API (control plane for the `conduence` CLI).
# One always-on container: the position watcher, Hedera publisher and per-user locks live
# in this process, so run exactly one replica.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /srv

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY supabase ./supabase

RUN useradd --system --uid 10001 conduence && chown -R conduence /srv
USER conduence

EXPOSE 8080
# Configuration comes from the environment (never baked in): see .env.example.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
