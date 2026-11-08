# cadastro-service

## CSV/S3 runtime handoff

The current integration branch adds `store/csv_store.py`: a private typed CSV-table archive with an
in-memory SQLite query projection. Set exactly one of CADASTRO_ESTADO_URI (file:/// or s3://) and
CADASTRO_DATABASE_URL (legacy PostgreSQL). No SQLite runtime database is persisted. S3 commits use
conditional writes and reload on ETag changes; failed/stale writes roll back with 503/409.
`cadastro-importar-csv --sqlite <seed>` bootstraps a new archive; the NCM loader supports this target.
Use the s3 extra for S3. `CADASTRO_TEST_CSV=1 uv run pytest -q` runs the domain suite against disposable
CSV state. Browser fixtures accept only a disposable file URI via CADASTRO_TEST_ESTADO_URI.
Deployment handoff: parent `docs/deploy/REPASSE-MATHEUS.md`. No live AWS verification is claimed.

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

Current user-approved scope (2026-11-08): the deleted worker's retrieval/enrichment capabilities run
as separate internal modules here (`busca/`, `enriquecimento/`, Yuri), reusing Rag-Tools and the fixed
PDM. Native ports replace the stubs when BUSCA_SERVICE_URL is empty. The optional HTTP adapter keeps
the existing payloads compatible. Cadastro still owns decisions and approved writes; no new service
or PDM upload/version-management flow is introduced. See [runbook](docs/busca-enriquecimento.md).

Invariants: nothing is physically deleted (no `DELETE` route; what would be a delete is a status
change); validation is deterministic code, never the LLM; the LLM suggests, rules and people decide.

## Stack

Python 3.11 · uv · FastAPI · Pydantic v2 · PostgreSQL (schema `cadastro`) · pytest.

## Commands

```bash
uv sync                                   # install
uv run pytest -q                          # tests (no real key needed; `db` tests skip without a DB)
uv run cadastro-service                   # run; needs the variables in .env.example in the environment
uv run cadastro-verificar-auditoria logs/enriquecimento/<sessao>   # verify local/S3 agent logs
uv run cadastro-importar --sqlite <etl/data/processed/materiais.sqlite>   # one-off seed import
uv run cadastro-carregar-ncm --arquivo dados/ncm/ncm_AAAA-MM-DD.json    # official NCM table (see dados/ncm/README.md)
docker build -t dogmode-cadastro .        # container
```

Database tests (marker `db`) need a disposable PostgreSQL; the `cadastro` schema is dropped and
recreated:

```bash
docker run -d --name cadastro-testdb -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 pgvector/pgvector:0.8.0-pg17
CADASTRO_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres uv run pytest -q
```

From the parent repository, `docker compose up --build` starts it on the internal network only.

## Configuration

Native retrieval uses `CADASTRO_BUSCA_BACKEND=lsa` (declared local baseline), or `neural` with the
existing cached semantic model settings. Model failure means incomplete search. Optional read-only
S3 inputs use `CADASTRO_BUSCA_S3_VIGENTE` and `CADASTRO_BUSCA_S3_NOVOS` plus the `s3` extra (container
build argument `CADASTRO_S3_EXTRA=1`). Enrichment uses `CADASTRO_LLM_MODEL_ENRIQUECE`,
`CADASTRO_ENRIQUECE_FONTES_PATH`, `CADASTRO_ENRIQUECE_MAX_PASSOS` and `ENRIQUECE_TIMEOUT_S`; all are
documented in `.env.example` and the runbook. Empty model/policy never grants unverified external data.
`CADASTRO_ENRIQUECE_AUDITORIA` selects a writable local directory (default `logs/enriquecimento`) or
an existing S3 audit prefix. Every investigation persists saneamento-compatible `eventos.jsonl` and
`sessao.json` with timestamps, state, provider token usage and chained hashes. No audit means no
agent action/proposal. Compose persists the logs in its own volume; S3 requires the existing `s3`
extra and scoped PutObject/GetObject on the chosen audit prefix, without master-data write access.
Catalog eligibility is independently checked against real-record source provenance, not request flags.
Review examples require confirmed attribute evidence. Existing public API/OpenAPI stays unchanged.

All variables are read by `src/cadastro/settings.py` and documented in `.env.example`. The service
reads only its process environment (no dotenv loading). It refuses to start, naming the variables,
when `ANTHROPIC_API_KEY`, `INTERNAL_SERVICE_TOKEN` or `CADASTRO_DATABASE_URL` is missing or empty.
Migrations (`src/cadastro/store/migracoes/*.sql`) are applied at startup under an advisory lock.

## Demo

With the stack running (parent `docker compose up --build`, seed imported) and the worker on:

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

Owns the PostgreSQL schema `cadastro` (role `cadastro_app`); never reads the `busca` schema or the ETL
SQLite at runtime. `cadastro-importar` copies the ETL seed once (PDM, materials, seed requests,
transformations, flags), turns the legacy "USAR COD" substitute into `codigo_ativo` when that code is
active, marks the last 15 base records as `registro_real`, and writes one `material.criado` outbox
event per material. Nothing is ever deleted: master data changes status.

## PDM read API
Authenticated User reads `GET /v1/pdm` and `GET /v1/pdm/classes?q=...&limite=10` use the loaded service PDM, not a synthetic dataset. Class search uses Rag-Tools BM25 without neural loading. Scores are relevance only. The local package source is `../Rag-Tools`; container builds require `docker build --build-context ragtools=../Rag-Tools -t dogmode-cadastro .`. Compose provides that named context. Only source/metadata enter the library context; no `.env`, artifacts or datasets. Global PDM rules and original workbook row locations are unavailable in this projection (`regras=[]`, `fonte.linha=0`).

Class-search policy `class-name-prefix-v1`: alphabetic name prefixes of at least three characters may expand against the loaded class-name vocabulary. Joint query coverage ranks before BM25 score. Codes, numbers and part numbers stay exact. Returned `expansoes` records expansions; retrieval still does not confirm a class or identity. This policy does not modify historical Rag-Tools benchmarks.

Policy update `class-name-prefix-v2` (user request): only noun/qualifier are indexed, alphabetic prefixes start at two letters, and every relevant lexical term must match a name. Full PDM ids use a separate exact lookup. With a configured cached local model, empty lexical results invoke semantic retrieval of those same name documents. No attributes, units, NCM, materials or umbrella lists enter this index. Optional `semantic` installation and `CADASTRO_PDM_SEMANTIC_MODEL`/`REVISION`/`DEVICE` configure it; absent configuration explicitly leaves lexical-only operation. Weights are local-only and no LSA substitution occurs on failure. Backend failure answers 503. The local preview model is configurable, not a declared model winner. Unit doubles test routing only; the local neural diagnostic is separate.

Compose forwards the PDM semantic settings. Set PDM_SEMANTIC_EXTRA=1 when building a neural-enabled image; default builds stay lexical-only. Model weights must be cached separately; no model download occurs during a request. The real local preview currently uses Qwen0.6B with its configured query instruction, decoded to an actual newline and applied once. Short title-only semantic diagnostics are exploratory and are not comparable to the historical full-document benchmark.

## Disposable browser integration fixture

`uv run python scripts/browser_integration.py` seeds a fresh database selected by
`CADASTRO_TEST_DATABASE_URL` and serves the real pipeline on loopback port 18088. It refuses a
nonempty material table. The default LLM is scripted; PostgreSQL, native retrieval, decisions,
evidence, audit, writes and outbox remain real. The NCM table is explicitly a test fixture.
`--claude --modelo <id>` opts into at most three paid model calls using the process key; no dotenv
is loaded by the script. Never point this fixture at production or reuse its fixed internal token.
The frontend's `docs/integracao-cadastro.md` describes the signed Rust test gateway and browser suite.
