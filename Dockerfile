FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PUID=1000 \
    PGID=1000 \
    TZ=Europe/Stockholm

RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 appuser

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app/ ./app/
COPY docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

RUN mkdir -p /app/downloads /app/config \
    && chown -R appuser:appuser /app \
    # PUID may be any uid, and COPY preserves whatever modes the build host had,
    # so make the code readable regardless of who ends up running it.
    && chmod -R a+rX /app

EXPOSE 8000

# Starts as root so the entrypoint can apply PUID/PGID, then drops to appuser
# via gosu — uvicorn itself never runs as root.
ENTRYPOINT ["docker-entrypoint.sh"]
#
# The graceful timeout is what lets it stop at all while a browser is open: the
# /api/events stream never ends by itself, and Docker kills the app after 10 s.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "3"]
