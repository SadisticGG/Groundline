FROM ghcr.io/astral-sh/uv:0.9.30-python3.13-bookworm-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src src
RUN uv sync --locked --no-dev --no-editable

FROM node:22-bookworm-slim AS web
WORKDIR /web
RUN npm install --global pnpm@10.1.0
COPY web/package.json web/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY web .
RUN pnpm build

FROM python:3.13-slim-bookworm
RUN useradd --system --uid 10001 groundline && install -d -o groundline /data
COPY --from=build /app/.venv /app/.venv
COPY --from=web /web/dist /srv/web
ENV GROUNDLINE_WEB_DIR=/srv/web
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER groundline
EXPOSE 8000
CMD ["uvicorn", "groundline.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "3"]
