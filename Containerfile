# Control plane image: the /ui-api backend proxy, run with uvicorn as an unprivileged user.
# Backend API keys come from env vars or mounted files named in config.toml; none are baked in.
#
#   podman build -t ec-ctrlplane -f Containerfile .
#   podman run -p 8900:8900 -v ./config.toml:/config/config.toml:ro,Z \
#     -e EC_LOCAL_KEY=ec_xxxxxxxx_... ec-ctrlplane

ARG PYTHON_IMAGE=docker.io/library/python:3.12-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13

FROM ${UV_IMAGE} AS uv

# --- build stage -----------------------------------------------------------
FROM ${PYTHON_IMAGE} AS builder

COPY --from=uv /uv /usr/local/bin/uv

# Use the image's interpreter (same path in the runtime stage) and precompile bytecode.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Dependencies first, so this layer is cached until the lockfile changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Then the project itself, installed as a regular (non-editable) package.
COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- runtime stage ---------------------------------------------------------
FROM ${PYTHON_IMAGE}

COPY --from=builder /app/.venv /app/.venv

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    EC_CTRLPLANE_CONFIG=/config/config.toml

# Unprivileged and read-only at runtime, so any UID works (including arbitrary UIDs
# assigned by OpenShift). Mount config.toml (and any key files) under /config.
USER 1001
WORKDIR /config
EXPOSE 8900

# Listen on all interfaces inside the container, whatever server.host says.
ENTRYPOINT ["ec-ctrlplane"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8900"]
