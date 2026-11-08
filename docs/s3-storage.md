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
CADASTRO_STORAGE_URI points to a local snapshot path or s3://bucket/cadastro/state.zip.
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
