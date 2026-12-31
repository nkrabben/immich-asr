# Immich ASR image. Built and run on the Immich Docker host; see README.md.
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
RUN uv sync --locked --no-dev

# Run unprivileged. Named volumes mounted on these folders inherit the ownership.
RUN useradd --uid 1000 --user-group --no-create-home asr \
    && mkdir /data /models && chown asr:asr /data /models
USER asr

ENV DATA_DIR=/data \
    HF_HOME=/models \
    HF_HUB_DISABLE_TELEMETRY=1
VOLUME ["/data", "/models"]

ENTRYPOINT ["/app/.venv/bin/immich-asr"]
CMD ["--help"]
