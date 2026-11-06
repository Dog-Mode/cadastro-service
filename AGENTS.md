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

Not here: the index, Busca exemplos, Busca similares and Enriquece belong to the `busca-service`
(Yuri), consumed through the contracts in the parent `contracts/`; until it exists, a local stub with
the same interface is used.

Invariants: nothing is physically deleted (no `DELETE` route; what would be a delete is a status
change); validation is deterministic code, never the LLM; the LLM suggests, rules and people decide.

## Stack

Python 3.11 · uv · FastAPI · Pydantic v2 · PostgreSQL (schema `cadastro`) · pytest.

## Commands

```bash
uv sync                                   # install
uv run pytest -q                          # tests (no real key needed; `db` tests skip without a DB)
uv run cadastro-service                   # run; needs the variables in .env.example in the environment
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

All variables are read by `src/cadastro/settings.py` and documented in `.env.example`. The service
reads only its process environment (no dotenv loading). It refuses to start, naming the variables,
when `ANTHROPIC_API_KEY`, `INTERNAL_SERVICE_TOKEN` or `CADASTRO_DATABASE_URL` is missing or empty.
Migrations (`src/cadastro/store/migracoes/*.sql`) are applied at startup under an advisory lock.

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
- Tests: pytest, table-driven with explicit ids. Tests build `Settings` in code and use the fake LLM
  client; tests marked `llm_real` are skipped without `ANTHROPIC_API_KEY`.

## Contracts

`GET /health` is public and dependency-free. The OpenAPI document is served at `/openapi.json`.
Cross-service schemas live in the parent `contracts/` (changes need Miqueias and Yuri).

## Data

Owns the PostgreSQL schema `cadastro` (role `cadastro_app`); never reads the `busca` schema or the ETL
SQLite at runtime. `cadastro-importar` copies the ETL seed once (PDM, materials, seed requests,
transformations, flags), turns the legacy "USAR COD" substitute into `codigo_ativo` when that code is
active, marks the last 15 base records as `registro_real`, and writes one `material.criado` outbox
event per material. Nothing is ever deleted: master data changes status.
