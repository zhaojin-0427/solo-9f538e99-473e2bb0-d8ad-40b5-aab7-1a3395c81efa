# Ogg Opus millisecond clipping API — pure Python standard library.
# No third-party packages and no ffmpeg inside the image: the cutter works
# at the Ogg page / Opus packet level (stream copy, never re-encodes).
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    RECORDINGS_DIR=/data/recordings \
    HOST=0.0.0.0 \
    PORT=8080 \
    ALT_PORT=8000 \
    EXTRA_PORT=5000

WORKDIR /app

# Only the service package is needed in the image.
COPY app/ /app/app/

# The recordings volume is mounted read-only at runtime; the image itself
# ships no media.
RUN mkdir -p /data/recordings

EXPOSE 8080 8000 5000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3); sys.exit(0 if r.status==200 else 1)"

# Dual-listener entrypoint: 8080 (canonical) and 8000 (common alias).
CMD ["python", "-u", "-m", "app"]
