# Lists vast.ai offers and creates or destroys one GPU instance running LM
# Studio. See src/vast/__init__.py for how the instance tunnels back through
# ssh-tunnel.
FROM ghcr.io/astral-sh/uv:0.13.5 AS uv

FROM python:3.13-slim
# openssh-client provides ssh-keygen (per-instance tunnel keys) and ssh-keyscan
# (pins ssh-tunnel's host key on the instance). curl is for the healthcheck.
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client curl \
 && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, so editing the app does not reinstall them.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-editable
ENV PATH=/app/.venv/bin:$PATH
EXPOSE 8129
CMD ["vast"]
