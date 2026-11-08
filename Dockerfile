FROM python:3.11.9-slim-bookworm AS pdm-model
ARG PDM_SEMANTIC_MODEL_ID=""
ARG PDM_SEMANTIC_MODEL_REVISION=""
ARG PDM_MODEL_HUB_URL="https://huggingface.co"
COPY scripts/download_pdm_model.py /download_pdm_model.py
RUN mkdir -p /models/pdm && if [ -n "$PDM_SEMANTIC_MODEL_ID" ]; then \
    python /download_pdm_model.py --repository "$PDM_SEMANTIC_MODEL_ID" \
      --revision "$PDM_SEMANTIC_MODEL_REVISION" --destination /models/pdm \
      --hub-url "$PDM_MODEL_HUB_URL"; fi

FROM python:3.11.9-slim-bookworm AS runtime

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
RUN uv sync --frozen --no-dev --no-install-project ${PDM_SEMANTIC_EXTRA:+--extra semantic}
COPY src ./src
RUN uv sync --frozen --no-dev ${PDM_SEMANTIC_EXTRA:+--extra semantic}
# Demo script and its fixed sample of requests (scripts/demo.py).
COPY scripts ./scripts
COPY tests/fixtures/pedidos_amostra.json ./tests/fixtures/pedidos_amostra.json
COPY --from=pdm-model /models /models
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/runs \
    && chown app:app /app/runs
USER app

EXPOSE 8000
CMD ["/app/.venv/bin/cadastro-service"]
