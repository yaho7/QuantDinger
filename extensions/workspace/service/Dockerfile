FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58
RUN apt-get update && apt-get install -y --no-install-recommends git bash ca-certificates \
    && rm -r /var/lib/apt/lists/*
WORKDIR /opt/workspace
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY project.py server.py ./
CMD ["/opt/workspace/.venv/bin/python", "-I", "-B", "server.py"]
