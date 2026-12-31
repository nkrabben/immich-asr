# Immich ASR image. Built and run on the Immich Docker host; see README.md.

# --- 1. Build the page to static files ---
FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# --- 2. Python app ---
FROM python:3.12-slim-trixie

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app
# Dependencies first, so code changes don't re-download them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src/ src/
# Editable install on purpose: web.py finds the page at /app/web/build, relative to its own file.
RUN uv sync --locked --no-dev
COPY --from=web /web/build web/build

# Run unprivileged. Named volumes mounted on these folders inherit the ownership.
RUN useradd --uid 1000 --user-group --no-create-home asr \
    && mkdir /data /models && chown asr:asr /data /models
USER asr

ENV DATA_DIR=/data \
    HF_HOME=/models \
    HF_HUB_DISABLE_TELEMETRY=1
VOLUME ["/data", "/models"]
EXPOSE 8080

# /api/session is open without a login, so it works as a liveness check.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/session', timeout=4)"]

ENTRYPOINT ["/app/.venv/bin/immich-asr"]
CMD ["serve"]
