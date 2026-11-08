# Native retrieval and enrichment

Delivery: cadastro-service#19. The current PDM is unchanged. Busca and Enriquecimento are separate
modules inside the existing Cadastro runtime. No replacement worker, public endpoint, PDM upload,
S3 master write or browser-auth flow is introduced. Existing HTTP port compatibility is retained.

## Flow

Request -> fixed PDM schema -> evidence-backed same-family examples -> extraction -> normalization
-> eligible enrichment -> exact/BM25/semantic candidates -> deterministic DECIDE -> clarification or
review. Approved material writes still belong exclusively to Cadastro.

`BUSCA_SERVICE_URL` empty selects the native modules. `BuscaLocal` reads the current owned tables,
builds content-addressed Rag-Tools indexes off the event loop and refreshes when their documents
change. Exact manufacturer/full reference dominates ranking. RRF combines BM25 and semantic ranks;
scores are ordering only. The default `CADASTRO_BUSCA_BACKEND=lsa` is explicitly a corpus-fitted local
baseline, not pretrained neural semantics. `neural` uses the existing cached/pinned model settings
and semantic extra; missing weights/configuration returns incomplete search, never silent LSA.
The container's `PDM_SEMANTIC_EXTRA=1` installs that existing extra; weights must be cached separately.

Failed modes or truncated candidate results are incomplete. DECIDE then confirms neither novelty nor
uniqueness. Candidate values are reread from the owning source, never recovered from vector text.
Examples exclude held-out keys and require confirmed structured values with matching evidence.
Legacy records without reviewed attribute evidence are candidates, but not prompt examples.

## Enrichment configuration

Set `CADASTRO_LLM_MODEL_ENRIQUECE` to the model available to your Anthropic account; the existing
`ANTHROPIC_API_KEY` is shared server-side. Empty model disables Claude investigation explicitly;
confirmed base copying and deterministic PDM defaults remain available. The request must have a
missing applicable mandatory attribute and a manufacturer/reference or standardized reference.

Source priority: preserved attachment, fixed PDM defaults (unit/single class NCM only), confirmed and
evidenced same-manufacturer/reference base values, then operator-configured external documents.
Conflicting confirmed values remain unresolved; lower-priority sources cannot overrule them.
All accepted values stay `proposto_aguardando_validacao`; a decisive proposal cannot prove JA_EXISTE.
Proposals and rejected evidence are recorded under the request's `fontes_enriquecimento` execution
step. Steps/source IDs and failures are logged with the correlation ID, without keys or raw documents.

Use `config/fontes_enriquecimento.example.json` as an empty policy template. Set
`CADASTRO_ENRIQUECE_FONTES_PATH` to a server-side JSON policy, with entries shaped as follows:

```json
{
  "fontes": [{
    "id": "ficha-homologada",
    "id_pdm": "PDM020",
    "tipo": "CATALOGO_FABRICANTE",
    "fabricante": "FABRICANTE DA FICHA",
    "url": "https://<dominio-homologado>/<pagina-da-ficha>",
    "atributos": ["ATRIBUTO EXATO DO PDM"],
    "aliases": {"ATRIBUTO EXATO DO PDM": ["rotulo literal na ficha"]},
    "versao_data": "data ou revisao verificada da ficha"
  }]
}
```

Replace the example placeholders with verified source metadata; the repository does not invent a
manufacturer URL or date. A URL may contain `{referencia}`, escaped by code. Set
`ALLOWLIST_DOMINIOS_PATH` to the existing shared YAML policy as well; a source configuration cannot
grant itself a domain permission. Missing policies reject external lookup.

For `tipo=NORMA`, supply `referencias` with the exact standardized references supported by that
document and list only attributes it actually defines. Fastener resistance classes are never taken
from geometry standards. Catalog/CA requests require an independently matched owned real-product
record (`registro_real` plus exact manufacturer/reference/family); a model/request flag is insufficient.
No catalog lookup is performed for fictitious records.

The agent chooses only policy source IDs; it cannot execute SQL, invent URLs, approve data or change
the pipeline. `CADASTRO_ENRIQUECE_MAX_PASSOS` bounds external steps (default 6, max 8), plus at most
one attachment extraction; `ENRIQUECE_TIMEOUT_S` caps the complete investigation. Each source is at
most 500 KB; only complete product lines enter the context, capped at 20,000 characters per document.
HTTPS, allowlisted host, checked and pinned public IP, verified TLS/SNI, no proxy environment and no
redirects. Only UTF-8 HTML/plain text are supported in this delivery; PDF/catalog discovery is not
implemented. Select a suitable technical page or supply a text attachment. Literal quotations must
bind the full reference, attribute label and allowed value on the same product line. Unsupported
table layouts/notations produce an unresolved gap, never a guessed conversion. This conservative
literal checker cannot independently establish the meaning of arbitrary natural-language claims;
values remain proposals for human review.

## Optional S3 read adapter

Install `uv sync --extra s3` locally. For containers, set `CADASTRO_S3_EXTRA=1` at build time. Configure
`CADASTRO_BUSCA_S3_VIGENTE=s3://bucket/.../vigente/vigente.json` and optionally
`CADASTRO_BUSCA_S3_NOVOS=s3://bucket/.../novos_cadastros`. Credentials use the standard AWS chain/task
role; no credentials are sent to the browser or written to config. No new AWS resources are needed.

The approved pointer must address an immutable `.../execucoes/<id>` in the same bucket, with SHA256
entries for `base_materiais.csv` and `mapa_codigos.csv`. CSV uses UTF-8, semicolon separators and the
original material column names. The accumulated map's header is exactly
`CODIGO_ORIGEM;CODIGO_VIGENTE`. This integration layout needs to be matched by the future saneamento
publisher; it does not claim that publisher already exists. Missing/invalid files fail search closed.

Read all approved append-only JSON publications by code, irrespective of timestamp. Already incorporated
or absorbed codes cannot be reintroduced. An unavailable/malformed publication fails the read rather
than claiming a complete partial base. Bounds: 32 MiB per object, 10,000 JSON publications per read;
exceeding either is an explicit failure. SQL-owned records take precedence over lagging publications.
Descriptions in CSV/15-column JSON have unknown structured attributes, so they cannot independently
confirm identity. Do not treat this adapter as approval of S3 master writes or a second material writer.

## Verification

Run `uv run pytest -q`. Database tests require an explicitly disposable
`CADASTRO_TEST_DATABASE_URL` (the suite drops/recreates its schema). Native ports are covered through
the real PostgreSQL + HTTP ASGI boundary. `scripts/verificar_busca_http.py` additionally exercises a
real loopback HTTP server with the same disposable database and scripted LLM; it never calls Claude.
S3 policy/integrity uses a fake client; external HTTP uses injected transports; neither proves live AWS
permissions or catalog availability. No API key is configured in the verification environment, so paid
Claude and real external enrichment are not claimed. Human-reviewed real-request evaluation remains
necessary before a quality claim. No PR workflow exists in Cadastro; these local checks are the gate.

The editable architecture lives in the parent at `docs/diagrams/busca-enriquecimento.drawio`.

## Agent audit (same format as saneamento)

Every investigation now creates `<CADASTRO_ENRIQUECE_AUDITORIA>/<sessao>/eventos.jsonl` and
`sessao.json`. Default: `logs/enriquecimento`, already excluded from Git. The session ID is UTC time
plus a random suffix, e.g. `20261108T125419Z-77a902`. Saneamento-compatible events have `seq`, `ts`,
`sessao`, `tipo`, `estado`, and `hash = SHA256(previous hash + canonical sorted JSON body)` starting
from 64 zeroes. The summary records status, event count, final hash/state, model and proposed values.

Events include start/request, tool intent **before** action (with its actual justification), tool
result/error/duration, model intent before the paid call, structured model response and provider usage,
deterministic attribute validation, blocks and final status. Source documents stay referenced by
location/hash; hidden reasoning is never logged. Known service secrets, API-key-shaped strings and
bearer tokens are redacted before hashing/writing. Fake providers have unknown token counts (`null`),
never invented usage. Request/session and provider usage are task-local so concurrent sessions cannot
share their log state. The pipeline's `fontes_enriquecimento` step records the session reference.

Audit writes are mandatory: the agent cannot execute a tool/model call without its durable intent
event, nor return proposals if final auditing fails. The normal pipeline routes audit failure to
FALHA_TECNICA. Model refusal/failure, timeout, invalid action and budget exhaustion are recorded as
interrupted; malformed actions are constrained to `consultar`/`concluir` by the structured schema.
Logs use atomic local replacements; S3 uses IfNoneMatch for new objects and IfMatch for subsequent
updates. This hash chain detects corruption against the retained summary; it is not a cryptographic
signature against an actor able to rewrite the entire audit and summary.

Compose stores audit under `/auditoria/enriquecimento` in the dedicated `cadastro-auditoria` volume,
owned by the non-root application user. It survives container recreation. For an existing S3
destination, install the `s3` extra and set `CADASTRO_ENRIQUECE_AUDITORIA` to
`s3://<bucket>/agent_logs/enriquecimento`. Grant only audit-prefix writes/reads to the service role;
this feature does not deploy AWS permissions or write material datasets.

Verify without another model call:

```bash
uv run cadastro-verificar-auditoria logs/enriquecimento/<sessao>
```

Explicit live smoke (one paid call, retries disabled, illustrative attachment, no material writes):

```bash
uv run --env-file .env python scripts/verificar_enriquecimento_claude.py --modelo <ID-disponivel-na-conta>
```

On 2026-11-08 the live smoke passed with the account's `claude-haiku-5-5`: proposed VEDACAO from the
illustrative attachment; 1,160 provider input tokens, 453 output tokens, seven audit events, valid
chain/summary and no leaked key. Session `20261108T125419Z-77a902` is a local generated artifact, not
committed data. An earlier live run was correctly blocked for an unsupported action; the model schema
and attachment instructions were tightened before the passing run. No real manufacturer lookup or
live S3 audit permission is claimed by this smoke.

### Initial checkpoint verification on 2026-11-08

- `uv run pytest -q` with a dedicated PostgreSQL 17 container: **292 passed, 2 skipped** (paid real-LLM
  tests), one existing pytest-asyncio event-loop-policy deprecation warning. Includes native ASGI
  pipeline outcomes, evidence-backed proposals, conflicts, network policy, S3 integrity and late additions.
- `uv run python scripts/verificar_busca_http.py`: actual Uvicorn loopback socket, health 200,
  unauthenticated 401, intake 202 and JA_EXISTE for 10293847, with native BM25/LSA and scripted LLM.
- Root `docker compose --env-file .env.example config --services`: gateway/frontend/PostgreSQL/Cadastro;
  no deleted worker runtime. Builds succeeded both without extras and with `CADASTRO_S3_EXTRA=1`.
- Started the built image against the disposable database; HTTP health and authenticated PDM reads work.
- Editable diagram XML parses, IDs are unique, and source/target references have no dangling IDs.
- No live Claude key is set; AWS/S3 and real catalog lookup are unverified. No blind real-data quality
  evaluation, deployment, source push or pull request is claimed by this checkpoint.

### Audit follow-up verification on 2026-11-08

- Full suite with disposable PostgreSQL: **305 passed, 2 skipped**; paid model checks were exercised
  separately by the one-call script, without injecting the real key into the unit/database suite.
- Live Claude smoke and the actual saneamento `check_chain` implementation both accepted the seven
  events of session `20261108T125419Z-77a902` with the same final hash.
- Tests cover redaction, altered/truncated events, missing/mismatching summary, source/model intent
  durability, final audit failure, concurrent sessions/provider usage, timeout and S3 conditional writes.
- Updated Docker image built. A non-root container created an audit in a dedicated named volume;
  another container verified it with the volume mounted read-only, demonstrating persistence across
  container removal. No real S3 writes, IAM changes or deployment were performed.
