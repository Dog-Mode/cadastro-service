# S3-backed Cadastro spreadsheets

## Overview
Matheus confirmed S3 on 2026-11-08. Cadastro#20 implements storage; parent #78 integrates the backend.
Keep the existing API, domain rules and pipeline. RDS remains reserved for future user data.
Analogue: store/db.py's transaction boundary and importacao/etl.py's typed seed mapping.

## Requirements
- REQ-1: The durable artifact is a versioned ZIP of CSV tables plus a schema manifest in S3. Materials, PDM,
  evidence, requests, queue and outbox share one atomic snapshot. Original source files are immutable.
  SQLite is only an in-memory query projection; no database file is persisted or uploaded.
- REQ-2: Serialize local transactions, fetch the current snapshot at each boundary and publish with
  If-Match (If-None-Match for first creation). CAS failure rolls back and returns explicit 409.
  Never replay approval/LLM side effects automatically. AWS transport retries are bounded; workers
  reacquire work on their next poll, clients retry the whole operation with the original idempotency key.
- REQ-3: Preserve text identifiers, null versus empty, JSON evidence and UTC timestamps. Enforce SQL
  constraints in the projection. Strict schema, member/row limits and expanded-byte limit reject bad archives.
- REQ-4: Preserve backend endpoints, auth, human approval and idempotency. Make idempotency keys user-scoped.
  Sequences, material/evidence/outbox and approval records publish atomically. Failed persistence never
  announces success. Empty storage is initialized explicitly; a missing snapshot never resets live state.
- REQ-5: Keep a local filesystem snapshot backend for credential-free development with the same CAS checks.
  Local files use a process lock, fsync and atomic replacement. S3 uses ECS task credentials, no embedded keys.
- REQ-6: Run existing use-case tests against snapshots plus restart, failure, CAS contention, corrupt archive,
  auth and exact preservation cases. Document limits and seed provenance. No partial PR.

## Interface
CADASTRO_STORAGE_URI points to a local snapshot path or s3://bucket/arquivos_sanitizados/cadastro/state.zip.
The archive has one UTF-8 CSV per table, schema version and per-column type metadata. Null is the escaped
sentinel \\N; text backslashes are escaped, so null/empty/literal \\N round-trip distinctly.
API contracts stay unchanged. Snapshot conflicts use erro.codigo=ARMAZENAMENTO_CONFLITANTE, HTTP409;
missing/corrupt/unavailable storage returns generic503. Deployment supplies a pre-seeded snapshot.

## Plan checks (grilling)
| Severity | Failure / evidence | Resolution |
|---|---|---|
| Blocker | SQL includes PostgreSQL row locks, arrays and sequences (worker.py, migration001, materiais.py). | Port queries explicitly to SQLite syntax; no runtime SQL rewriting. Run original service/pipeline tests. |
| Blocker | Two Fargate tasks during deployment can both write. | S3 whole-object CAS; rejected commit is not reported successful; test independent writers. |
| Serious | Per-stage writes can overwrite approved data if based on stale memory. | Fetch current durable snapshot before every transaction; no cached authoritative state. |
| Serious | Multiple files lose atomicity for material/evidence/outbox. | One archive is the commit unit; verify archive before publication. |
| Serious | Read errors treated as an empty dataset destroy data. | Initialization explicit; missing/corrupt snapshots fail closed. |
| Serious | Whole-snapshot write amplifies large datasets and stage logs. | Bound compressed/expanded sizes; record measured fixture cost. This is an MVP limit, not a large-scale design. |
| Serious | Existing idempotency lookup is global (servicos/pedidos.py). | Bind key to authenticated author, preserve same-user retry semantics. |
| Serious | Existing runtime startup pool requires PostgreSQL (app.py/settings.py). | Replace startup/importer/Compose settings together; preserve API errors and tests. |

Most likely failure is lost concurrent updates or a type coercion breaking validation. Two independent
store instances competing to commit plus the existing approval/pipeline suite are the cheapest proof.
The strongest version preserves all domain logic and uses only standard-library CSV/ZIP/SQLite plus boto3.

## Test cases
Existing API, pipeline, approval, outbox, PDM, validation and deterministic tests; startup from actual seed;
restart; two-writer conflict; upload timeout/failure; user-scoped idempotency; null/empty/leading-zero and
formula-like text round trips; malformed/oversized snapshots; no snapshot creation during ordinary reads.

## Shared S3 boundary

The canonical Saneamento briefing is `../saneamento-service/AGENTS.md` (`CLAUDE.md` points there).
Its shared format is original workbooks, immutable execution output, an approved current CSV/code map
and immutable `novos_cadastros/<date>/<code>.json` registrations. This snapshot is private Cadastro
workflow state, not that interchange format. Publishing new-registration events and reconciling the
approved current-base version remain part of parent #78; never point Saneamento at this ZIP.

## Operation and limits

Initialize once with `CADASTRO_STORAGE_URI=<path-or-s3-uri> cadastro-importar --sqlite <ETL-output>`.
The initializer refuses to replace any existing object. Start with the variables in `.env.example`.
No startup reset/migration occurs. For a schema change, create an explicitly migrated snapshot after
backup/review; a different schema hash is rejected rather than silently coerced.

A whole snapshot is read/decoded for every transaction and replaced for every write. This is a bounded
MVP persistence implementation, not a scalable data platform: 64 MiB archive, 256 MiB expanded CSV,
1 million rows per table. Large real seed performance and versioned-storage growth need measurement
before AWS rollout. One configured background worker per task; conditional publication still applies
when tasks overlap. SDK retries are capped at 3 attempts; a stale ETag yields 409, without replaying
LLM or approval effects. Retrying an uncertain request creation must reuse its user-scoped idempotency key.

CSV cells are archival data, not a safe human spreadsheet export: preserve exact leading zeros,
formula-like text and null (`\N`) versus empty strings. Import as text when inspecting an archive.
Application credentials permit read/write only on this private state prefix; no original-file writes
or object/version deletion. Recovery is an operator-reviewed restore from an exact S3 VersionId;
stop writers, validate the archive and publish conditionally. Never overwrite a live snapshot blindly.

Verification: complete service suite **273 passed / 2 skipped** (opt-in real Anthropic tests).
The non-root production image passed HTTP health, auth rejection, fixture PDM read, request creation,
container restart and repeated-idempotency-key checks. Its data directory is writable by uid10001.
S3 SDK parameters are covered by Stubber; separate real AWS CLI tests verified encryption, first-create
conflict, conditional replacement, stale ETag rejection and exact-version recovery. Synthetic versions
were removed. No source dataset or application IAM permission was changed. The service has no existing
pull-request CI workflow; these local checks are the current validation evidence.
Real dataset performance, real LLM behavior and full cloud integration remain unverified.
