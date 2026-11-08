FROM python:3.11.9-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

RUN pip install --no-cache-dir uv==0.11.29

COPY --from=ragtools /pyproject.toml /Rag-Tools/pyproject.toml
COPY --from=ragtools /src /Rag-Tools/src

WORKDIR /app
# Dependencies first so code changes do not invalidate the dependency layer.
COPY pyproject.toml uv.lock .python-version AGENTS.md ./
ARG PDM_SEMANTIC_EXTRA=""
ARG CADASTRO_S3_EXTRA=""
RUN uv sync --frozen --no-dev --no-install-project ${PDM_SEMANTIC_EXTRA:+--extra semantic} ${CADASTRO_S3_EXTRA:+--extra s3}
COPY src ./src
RUN uv sync --frozen --no-dev ${PDM_SEMANTIC_EXTRA:+--extra semantic} ${CADASTRO_S3_EXTRA:+--extra s3}
# Demo script and its fixed sample of requests (scripts/demo.py).
COPY scripts ./scripts
COPY tests/fixtures/pedidos_amostra.json ./tests/fixtures/pedidos_amostra.json

RUN useradd --create-home --uid 10001 app && mkdir -p /estado /auditoria /app/logs && chown app:app /estado /auditoria /app/logs
USER app

EXPOSE 8000
CMD ["/app/.venv/bin/cadastro-service"]
