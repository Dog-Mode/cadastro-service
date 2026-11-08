"""Private CSV snapshots with an in-memory SQL projection and compare-and-swap commits.

No SQLite database file is persisted. The archive is an internal transaction boundary, separate
from saneamento's 15-column interchange files. All rows/columns are typed JSON cells inside CSV.
"""

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cadastro.api.erros import ErroApi
from cadastro.store.db import _arquivos_migracao

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
logger = logging.getLogger(__name__)


def conflict():
    return ErroApi(
        409,
        "ESTADO_ALTERADO",
        "A base mudou durante a operação. Atualize e tente novamente.",
    )


class SnapshotStorage:
    def __init__(self, uri: str, client=None):
        self.uri, self.client = uri, client
        parsed = urlsplit(uri)
        if parsed.scheme == "s3":
            if (
                not parsed.netloc
                or not parsed.path.endswith(".zip")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Use s3://bucket/private-prefix/estado.zip")
            self.bucket, self.key = parsed.netloc, parsed.path.lstrip("/")
            if self.key.startswith(
                ("arquivos_originais/", "arquivos_sanitizados/", "agent_logs/")
            ):
                raise ValueError("Cadastro state must use its own private prefix")
            self.path = None
        elif (
            parsed.scheme == "file"
            and not parsed.netloc
            and parsed.path.endswith(".zip")
        ):
            self.path = Path(
                unquote(parsed.path.lstrip("/") if os.name == "nt" else parsed.path)
            )
        else:
            raise ValueError("Use a private s3:// or file:/// CSV archive URI")

    def s3(self):
        if self.client is None:
            import boto3
            from botocore.config import Config

            self.client = boto3.client(
                "s3",
                config=Config(
                    connect_timeout=3, read_timeout=10, retries={"max_attempts": 1}
                ),
            )
        return self.client

    def read(self, known_etag=None):
        if self.path is not None:
            try:
                with self.path.open("rb") as stream:
                    data = stream.read(MAX_ARCHIVE + 1)
            except FileNotFoundError:
                return None, None
            if len(data) > MAX_ARCHIVE:
                raise ValueError("Snapshot too large")
            return data, hashlib.sha256(data).hexdigest()
        try:
            condition = {"IfNoneMatch": known_etag} if known_etag else {}
            response = self.s3().get_object(Bucket=self.bucket, Key=self.key, **condition)
        except Exception as e:
            if known_etag and getattr(e, "response", {}).get("Error", {}).get("Code") in ("304", "NotModified"):
                return None, known_etag
            if getattr(e, "response", {}).get("Error", {}).get("Code") in (
                "NoSuchKey",
                "404",
            ):
                return None, None
            raise
        body = response["Body"]
        try:
            if response.get("ContentLength", 0) > MAX_ARCHIVE:
                raise ValueError("Snapshot too large")
            data = body.read(MAX_ARCHIVE + 1)
            if len(data) > MAX_ARCHIVE:
                raise ValueError("Snapshot too large")
            return data, response["ETag"]
        finally:
            body.close()

    def write(self, data: bytes, etag: str | None):
        if len(data) > MAX_ARCHIVE:
            raise ValueError("Snapshot too large")
        if self.path is None:
            condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
            try:
                return self.s3().put_object(
                    Bucket=self.bucket,
                    Key=self.key,
                    Body=data,
                    ContentType="application/zip",
                    ServerSideEncryption="AES256",
                    **condition,
                )["ETag"]
            except Exception as e:
                if getattr(e, "response", {}).get("Error", {}).get("Code") in (
                    "PreconditionFailed",
                    "412",
                    "ConditionalRequestConflict",
                ):
                    raise conflict() from None
                raise
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise conflict() from None
        temporary = None
        try:
            os.close(fd)
            _, current = self.read()
            if current != etag:
                raise conflict()
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            return hashlib.sha256(data).hexdigest()
        finally:
            if temporary and temporary.exists():
                temporary.unlink()
            lock.unlink()


def _json_cell(value):
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    raise TypeError("Unsupported snapshot value")


def _cell(value):
    if not isinstance(value, dict) or set(value) != {"type", "value"}:
        raise ValueError("Invalid typed cell")
    if value["type"] == "datetime":
        return datetime.fromisoformat(value["value"])
    if value["type"] == "date":
        return date.fromisoformat(value["value"])
    if value["type"] != "value":
        raise ValueError("Unknown cell type")
    return value["value"]


def _typed(value):
    if isinstance(value, datetime):
        return {"type": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"type": "date", "value": value.isoformat()}
    return {"type": "value", "value": value}


def projection():
    sqlite3.register_converter(
        "TIMESTAMPTZ", lambda b: datetime.fromisoformat(b.decode())
    )
    sqlite3.register_converter("DATE", lambda b: date.fromisoformat(b.decode()))
    sqlite3.register_converter("JSONB", lambda b: json.loads(b))
    sqlite3.register_converter("TEXTARRAY", lambda b: json.loads(b))
    sqlite3.register_converter("BOOLEAN", lambda b: bool(int(b)))
    db = sqlite3.connect(
        ":memory:", detect_types=sqlite3.PARSE_DECLTYPES, isolation_level=None
    )
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute(
        "CREATE TABLE _sequencias (nome TEXT PRIMARY KEY, valor INTEGER NOT NULL)"
    )
    for _, source in _arquivos_migracao():
        sql = re.sub(
            r"CREATE SEQUENCE (\w+) START (\d+);",
            lambda m: f"INSERT INTO _sequencias VALUES ('{m[1]}', {int(m[2]) - 1});",
            source,
        )
        sql = re.sub(
            r"bigserial PRIMARY KEY",
            "INTEGER PRIMARY KEY AUTOINCREMENT",
            sql,
            flags=re.IGNORECASE,
        )
        sql = sql.replace("text[]", "TEXTARRAY").replace("::jsonb", "")
        sql = re.sub(
            r"DEFAULT now\(\)",
            "DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))",
            sql,
        )
        db.executescript(sql)
    return db


def _tables(db):
    return {
        r[0]: [c[1] for c in db.execute(f'PRAGMA table_info("{r[0]}")')]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name != 'schema_migracao'"
        )
    }


def encode(db):
    output, manifest = io.BytesIO(), {"format": 1, "tables": {}}
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for table, columns in sorted(_tables(db).items()):
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
            writer.writerow(columns)
            count = 0
            for row in db.execute(f'SELECT * FROM "{table}"'):
                writer.writerow(
                    [json.dumps(_typed(v), ensure_ascii=False) for v in row]
                )
                count += 1
            data = buffer.getvalue().encode()
            manifest["tables"][table] = {
                "columns": columns,
                "rows": count,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            archive.writestr(table + ".csv", data)
        archive.writestr("manifest.json", json.dumps(manifest))
    return output.getvalue()


def _parameter(value):
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, default=_json_cell)
    if hasattr(value, "obj"):  # psycopg Jsonb used by existing internal callers.
        return json.dumps(value.obj, default=_json_cell)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def decode(data):
    if len(data) > MAX_ARCHIVE:
        raise ValueError("Snapshot too large")
    db = projection()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if (
                len(entries) > 64
                or sum(i.file_size for i in entries) > MAX_EXPANDED
                or len({i.filename for i in entries}) != len(entries)
            ):
                raise ValueError("Snapshot limits exceeded")
            manifest = json.loads(archive.read("manifest.json"))
            tables = _tables(db)
            if (
                manifest.get("format") != 1
                or set(manifest.get("tables", {})) != set(tables)
                or set(archive.namelist())
                != {t + ".csv" for t in tables} | {"manifest.json"}
            ):
                raise ValueError("Unknown snapshot schema")
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN")
            for table, columns in tables.items():
                entry = manifest["tables"][table]
                content = archive.read(table + ".csv")
                if (
                    entry["columns"] != columns
                    or hashlib.sha256(content).hexdigest() != entry["sha256"]
                ):
                    raise ValueError("Snapshot integrity mismatch")
                reader = csv.reader(io.StringIO(content.decode()), delimiter=";")
                if next(reader) != columns:
                    raise ValueError("Snapshot columns mismatch")
                db.execute(f'DELETE FROM "{table}"')
                count = 0
                for row in reader:
                    if len(row) != len(columns):
                        raise ValueError("Snapshot row mismatch")
                    db.execute(
                        f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in columns)})',
                        [_parameter(_cell(json.loads(v))) for v in row],
                    )
                    count += 1
                if count != entry["rows"]:
                    raise ValueError("Snapshot row count mismatch")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Snapshot references mismatch")
            db.execute("COMMIT")
            db.execute("PRAGMA foreign_keys=ON")
        return db
    except BaseException:
        db.close()
        raise


def translate(sql):
    sql = re.sub(r"\bFOR UPDATE(?: SKIP LOCKED)?", "", sql, flags=re.IGNORECASE)
    sql = sql.replace("::jsonb", "")
    sql = re.sub(
        r"(\b\w+(?:\.\w+)?)\s*=\s*ANY\(%s\)",
        r"\1 IN (SELECT value FROM json_each(%s))",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"now\(\)\s*([+-])\s*interval '([^']+)'",
        lambda m: "strftime('%Y-%m-%dT%H:%M:%f+00:00','now','" + m[1] + m[2] + "')",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"now\(\)",
        "strftime('%Y-%m-%dT%H:%M:%f+00:00','now')",
        sql,
        flags=re.IGNORECASE,
    )
    return sql.replace("%s", "?")


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    async def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]

    @property
    def rowcount(self):
        return self.cursor.rowcount


class CsvConnection:
    csv_projection = True

    def __init__(self, db):
        self.db, self.depth = db, 0

    async def execute(self, sql, params=()):
        if sql.startswith("SET TRANSACTION"):
            return Cursor(self.db.execute("SELECT 1 WHERE 0"))
        sequence = re.fullmatch(r"SELECT nextval\('(\w+)'\) AS (\w+)", sql.strip())
        if sequence:
            return Cursor(
                self.db.execute(
                    f'UPDATE _sequencias SET valor=valor+1 WHERE nome=? RETURNING valor AS "{sequence[2]}"',
                    (sequence[1],),
                )
            )
        try:
            return Cursor(
                self.db.execute(translate(sql), tuple(_parameter(p) for p in params))
            )
        except sqlite3.IntegrityError:
            raise conflict() from None

    async def commit(self):
        pass  # The owning pool publishes the whole transaction before returning.

    @asynccontextmanager
    async def transaction(self):
        self.depth += 1
        name = f"nested_{self.depth}"
        self.db.execute(f"SAVEPOINT {name}")
        try:
            yield
            self.db.execute(f"RELEASE {name}")
        except BaseException:
            self.db.execute(f"ROLLBACK TO {name}")
            self.db.execute(f"RELEASE {name}")
            raise
        finally:
            self.depth -= 1


class CsvPool:
    def __init__(self, storage):
        self.storage, self.lock = storage, asyncio.Lock()
        self.db, self.etag = projection(), None

    async def open(self):
        data, self.etag = await asyncio.to_thread(self.storage.read)
        if data is not None:
            self.db.close()
            self.db = decode(data)
        return self

    @asynccontextmanager
    async def connection(self):
        async with self.lock:
            phase = "read"
            try:
                data, etag = await asyncio.to_thread(self.storage.read, self.etag)
                if etag != self.etag:
                    if data is None:
                        raise ValueError("Previously committed state disappeared")
                    loaded = decode(data)
                    self.db.close()
                    self.db, self.etag = loaded, etag
                before = self.db.total_changes
                self.db.execute("BEGIN")
                try:
                    phase = "application"
                    yield CsvConnection(self.db)
                    phase = "publish"
                    if self.db.execute("PRAGMA foreign_key_check").fetchone():
                        raise ValueError("Invalid transaction references")
                    if self.db.total_changes != before:
                        snapshot = encode(self.db)
                        self.etag = await asyncio.to_thread(
                            self.storage.write, snapshot, self.etag
                        )
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
            except ErroApi:
                raise
            except Exception as exc:
                if phase == "application" and not isinstance(exc, sqlite3.Error):
                    raise
                logger.exception("CSV transaction failed (%s)", type(exc).__name__)
                raise ErroApi(
                    503,
                    "PERSISTENCIA_INDISPONIVEL",
                    "A base está indisponível. Nenhuma gravação foi confirmada.",
                ) from None

    async def close(self):
        self.db.close()
