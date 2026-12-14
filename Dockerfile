FROM ghcr.io/astral-sh/uv:0.12.7 AS uv

FROM python:3.12-slim AS source
LABEL org.opencontainers.image.title="Streaming Tech Hindsight MCP" \
      org.opencontainers.image.source="https://github.com/Streaming-Tech/hindsight-mcp"
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY LICENSE.md LICENSE-API-schema NOTICE.md mirror.py server.py ./
COPY src ./src
RUN chmod -R a+rX /app

FROM source AS test
COPY test_mirror.py test_http.py server-openapi.json ./
RUN uv sync --locked --no-install-project \
    && chmod a+r test_mirror.py test_http.py server-openapi.json
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 1000:1000
RUN /app/.venv/bin/python -m unittest discover -s . -p 'test_*.py' -v

FROM python:3.12-slim AS runtime
LABEL org.opencontainers.image.title="Streaming Tech Hindsight MCP" \
      org.opencontainers.image.source="https://github.com/Streaming-Tech/hindsight-mcp"
WORKDIR /app
COPY --from=source /app/.venv /app/.venv
COPY --from=source /app/LICENSE.md /app/LICENSE-API-schema /app/NOTICE.md /app/mirror.py /app/server.py ./
COPY --from=source /app/src ./src
RUN mkdir /state && chown 1000:1000 /state
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000 MIRROR_STATE_DIR=/state MCP_TRANSPORT=streamable-http
USER 1000:1000
RUN /app/.venv/bin/python -c "import server"
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import os; from urllib.request import urlopen; urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=3).close()"]
CMD ["/app/.venv/bin/python", "/app/server.py"]
