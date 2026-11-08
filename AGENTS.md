# cadastro-service

Cadastro de materiais (Hackathon VX · Desafio 01). Domain rules and the problem briefing live in the
parent repository's `AGENTS.md`; the approved plan is `docs/planos/pipeline-cadastro.md` there. This
file covers only this service.

## Owner

Miqueias (M3 — escrita e orquestração). The owner decides stack and conventions.

## Responsibility

Own material registration end to end: receive requests (portal, e-mail, spreadsheet) from the gateway,
run the fixed CADASTRO pipeline (Classifica → Schema PDM → Busca exemplos → Extrai JSON → Normaliza →
Enriquece → Busca similares → Decide → Validação), keep the decision with per-attribute evidence, and
write materials only on an explicit request by the cadastrista. Also runs the saneamento trigger,
which reuses the pipeline and produces proposals instead of writes. Owns the canonical normalization.

The worker-service repository was retired. Material retrieval currently uses the local exact/keyword
implementation; external enrichment returns no findings. A future provider must follow parent contracts.
Rag-Tools supplies PDM class retrieval; it is not a deployed replacement for all former worker contracts.

Invariants: nothing is physically deleted (no `DELETE` route; what would be a delete is a status
change); validation is deterministic code, never the LLM; the LLM suggests, rules and people decide.

## Stack

Python 3.11 · uv · FastAPI · Pydantic v2 · versioned S3 CSV snapshots; SQLite query projection in memory only · pytest.

## Commands

```bash
uv sync                                   # install
uv run pytest -q                          # tests (no real key or database server needed)
uv run cadastro-service                   # run; needs .env.example variables and a pre-seeded snapshot
uv run cadastro-importar --sqlite <etl/data/processed/materiais.sqlite>   # one-off seed import
uv run cadastro-carregar-ncm --arquivo dados/ncm/ncm_AAAA-MM-DD.json    # official NCM table (see dados/ncm/README.md)
docker build -t dogmode-cadastro .        # container
```

Tests marked `db` run against isolated local CSV snapshots. Local persistence uses atomic file replacement;
AWS uses conditional S3 writes. No PostgreSQL or persistent SQLite database is needed.
Build with the Rag-Tools context: `docker build --build-context ragtools=../Rag-Tools -t dogmode-cadastro .`.

## Configuration

Variables are read by `src/cadastro/settings.py` from the process environment only. `ANTHROPIC_API_KEY`,
`INTERNAL_SERVICE_TOKEN` and the per-stage model settings remain required. `CADASTRO_STORAGE_URI` selects
an existing local snapshot (default `runs/cadastro/state.zip`) or `s3://bucket/arquivos_sanitizados/cadastro/state.zip`.
Startup fails closed if the snapshot is missing/corrupt/unreadable. `cadastro-importar` initializes it once
from the ETL seed; repeated initialization never replaces data. AWS uses the standard task-role credentials.
Format, limits, conflict handling and recovery: [S3 storage](docs/s3-storage.md).

## Demo

With the stack running (parent `docker compose up --build`, seed imported) and the request-processing loop enabled:

```bash
docker compose exec cadastro /app/.venv/bin/python scripts/demo.py     # inside the Compose network
# or, with the service running on the host:
CADASTRO_URL=http://127.0.0.1:8000 INTERNAL_SERVICE_TOKEN=... uv run python scripts/demo.py
```

It sends the fixed sample of real requests (`tests/fixtures/pedidos_amostra.json`) and prints the path,
class, output and the question for each one. Without `ANTHROPIC_API_KEY` the service does not start;
the automated end-to-end test (`tests/test_ponta_a_ponta.py`) covers the same sample with the fake LLM.

## Conventions

- Identifiers, comments, docstrings, commits and docs in English; user-facing strings (API messages,
  questions to the requester) in Portuguese. Domain terms from the briefing keep their Portuguese
  names (`pedido`, `material`, `proposta`, `evidencia`).
- Python defaults of the parent `rules/coding-standards.md`: modern typing, Google docstrings,
  `%`-style lazy logging, `logger = logging.getLogger(__name__)`, no `print`.
- Errors: tools and clients log and degrade; routes raise `ErroApi` with a generic message. Every error
  answers `{"erro": {"codigo", "mensagem", "detalhes"}}`; no exception text reaches the client.
- Every non-health route depends on `exigir_papel(...)`, which first checks `X-Internal-Token` and only
  then reads `X-User-Id`/`X-User-Role` (and `X-Service-Name` for the `servico` role).
- User is the sole human role. The gateway maps Cognito group `User` to internal `cadastrista`;
  `solicitante` is rejected as a role. Original request authorship and evidence vocabulary are retained.
  User can submit requests and review the analyst queues; clarification answers still require the
  original author. The `servico` identity remains restricted to the worker's outbox operations.
- Tests: pytest, table-driven with explicit ids. Tests build `Settings` in code and use the fake LLM
  client; tests marked `llm_real` are skipped without `ANTHROPIC_API_KEY`.

## Contracts

`GET /health` is public and dependency-free. The OpenAPI document is versioned in `openapi.json`
(a test fails when it drifts from the routes); regenerate it with
`uv run python scripts/exportar_openapi.py`.

| Route | Role | Meaning |
|---|---|---|
| `POST /v1/pedidos` (+ `Idempotency-Key`) | User (`cadastrista`) | Register a request; 202, the pipeline runs in the background |
| `GET /v1/pedidos/{id}` | User (`cadastrista`) | Status, decision, side-by-side comparison, evidence, steps |
| `POST /v1/pedidos/{id}/respostas` | User (original author) | Answer to "falta informação" or "não sei" |
| `POST /v1/pedidos/{id}/cancelar` | User (`cadastrista`) | Status CANCELADO |
| `POST /v1/pedidos/{id}/resolucoes` | cadastrista | USAR_CODIGO / TRATAR_COMO_NOVO / DEVOLVER / REPROCESSAR |
| `GET /v1/filas/{fila}` | cadastrista | POSSIVEL_DUPLICATA, ITEM_NOVO, SEM_PDM, FALHA_TECNICA, INFORMACAO_INSUFICIENTE |
| `POST /v1/materiais` | cadastrista | Create a material from a queued request (validated, evidence approved) |
| `PUT /v1/materiais/{codigo}` | cadastrista | Apply an APPROVED proposal |
| `GET /v1/materiais/{codigo}` | User (`cadastrista`) | Material, attribute states, evidence, links |
| `POST /v1/equivalencias`, `/{id}/desativar` | cadastrista | Link (never a merge) and its deactivation |
| `GET /v1/propostas`, `POST /{id}/aprovar`, `/{id}/rejeitar` | cadastrista | Proposals and their history |
| `GET /v1/eventos?status=pendente`, `POST /v1/eventos/{id}/ack` | servico (`worker-service`) | Outbox polling |

There is no `DELETE` route. Cross-service schemas live in the parent `contracts/` (changes need
Miqueias and Yuri); the worker-service client follows the proposed v1 schemas.

## Data

Owns the CSV snapshot containing PDM, materials, requests, approvals, per-attribute evidence and outbox.
A ZIP is the atomic commit unit: either every affected table is published or none is. Each transaction
reads the current snapshot and writes conditionally against its ETag. A stale writer returns 409;
validation and persistence failures never report a successful write. SQLite exists only in memory to
query the tables and enforce constraints. It is never persisted or uploaded.

`cadastro-importar` reads the ETL SQLite only during initial import, preserves original values, turns the
legacy substitute into `codigo_ativo` only when active, marks the last 15 seed materials as real and emits
one outbox event per material. Original workbooks and the ETL seed remain untouched. Nothing is physically
deleted by the API. Idempotency keys are scoped to the authenticated user.

## PDM read API
Authenticated User reads `GET /v1/pdm` and `GET /v1/pdm/classes?q=...&limite=10` use the loaded service PDM, not a synthetic dataset. Class search uses Rag-Tools BM25 without neural loading. Scores are relevance only. The local package source is `../Rag-Tools`; container builds require `docker build --build-context ragtools=../Rag-Tools -t dogmode-cadastro .`. Compose provides that named context. Only source/metadata enter the library context; no `.env`, artifacts or datasets. Global PDM rules and original workbook row locations are unavailable in this projection (`regras=[]`, `fonte.linha=0`).

Class-search policy `class-name-prefix-v1`: alphabetic name prefixes of at least three characters may expand against the loaded class-name vocabulary. Joint query coverage ranks before BM25 score. Codes, numbers and part numbers stay exact. Returned `expansoes` records expansions; retrieval still does not confirm a class or identity. This policy does not modify historical Rag-Tools benchmarks.

Policy update `class-name-prefix-v2` (user request): only noun/qualifier are indexed, alphabetic prefixes start at two letters, and every relevant lexical term must match a name. Full PDM ids use a separate exact lookup. With a configured cached local model, empty lexical results invoke semantic retrieval of those same name documents. No attributes, units, NCM, materials or umbrella lists enter this index. Optional `semantic` installation and `CADASTRO_PDM_SEMANTIC_MODEL`/`REVISION`/`DEVICE` configure it; absent configuration explicitly leaves lexical-only operation. Weights are local-only and no LSA substitution occurs on failure. Backend failure answers 503. The local preview model is configurable, not a declared model winner. Unit doubles test routing only; the local neural diagnostic is separate.

Compose forwards the PDM semantic settings. Set PDM_SEMANTIC_EXTRA=1 when building a neural-enabled image; default builds stay lexical-only. Model weights must be cached separately; no model download occurs during a request. The real local preview currently uses Qwen0.6B with its configured query instruction, decoded to an actual newline and applied once. Short title-only semantic diagnostics are exploratory and are not comparable to the historical full-document benchmark.

## Shared S3 integration

`CADASTRO_VIGENTE_URI` reads the approved, hashed current-base manifest; the owner applies its canonical descriptions and absorbed-code map while preserving originals and recording the approval in outbox history. New material creation synchronizes first. `CADASTRO_PUBLICACAO_PREFIXO` publishes the approved registration from the durable outbox with create-only writes; exact retries are idempotent. Legacy seed events are excluded. Rag-Tools BM25/LSA/RRF ranks owned material records and extraction examples; scores do not establish identity. LSA is the local baseline, not a pretrained neural model. External enrichment remains explicitly unavailable when no provider is configured.

## CPU semantic container

Build the optional CPU semantic image with explicit immutable model inputs:

```bash
docker build --build-context ragtools=../Rag-Tools \
  --build-arg PDM_SEMANTIC_EXTRA=1 \
  --build-arg PDM_SEMANTIC_MODEL_ID=BAAI/bge-m3 \
  --build-arg PDM_SEMANTIC_MODEL_REVISION=5617a9f61b028005a4858fdac845db406aefb181 \
  -t dogmode-cadastro-semantic .
```

The downloader checks each object against the pinned repository metadata and records SHA256 hashes
in `/models/pdm/snapshot-provenance.json`. The Linux semantic extra uses CPU-only PyTorch from the
official CPU index; no CUDA packages are installed. Runtime sets `CADASTRO_PDM_SEMANTIC_MODEL=/models/pdm`,
`CADASTRO_PDM_SEMANTIC_REVISION` to the same immutable revision, and device `cpu`. Configured semantic
indexes warm before startup completes; missing/unloadable weights fail startup rather than silently
returning lexical results. `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` prevent request-time downloads.
The original model has about 2.3 GB of trusted pinned PyTorch weights; allow memory for weights and the
other domain containers. Ordinary builds omit the model and retain explicit lexical-only operation.
