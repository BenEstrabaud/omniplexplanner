FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_DIR=/state \
    PUBLIC_DIR=/app/web/public

WORKDIR /app
COPY builder/requirements.txt builder/
RUN pip install --no-cache-dir -r builder/requirements.txt

COPY builder/ builder/
COPY web/ web/

# /state holds every cache: schedules, seat counts, posters, IMDb/RT/MC lookups.
RUN useradd --system --uid 10001 app && mkdir /state && chown app /state
USER app
WORKDIR /app/builder

EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]
