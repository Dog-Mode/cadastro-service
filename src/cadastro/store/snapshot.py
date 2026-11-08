"""Atomic CSV snapshots with an ephemeral relational query projection."""

import asyncio
import csv
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from cadastro.api.erros import ErroApi

MAX_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_ROWS = 1_000_000
_SCHEMA = files('cadastro.store').joinpath('schema.sql').read_text()
_SCHEMA_HASH = hashlib.sha256(_SCHEMA.encode()).hexdigest()


async def _offload(function, *args):
    """Finish an in-flight operation before cancellation releases its connection."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        finally:
            raise


def unavailable() -> ErroApi:
    return ErroApi(503, 'ARMAZENAMENTO_INDISPONIVEL', 'Armazenamento indisponível. Tente novamente.')


def conflict() -> ErroApi:
    return ErroApi(409, 'ARMAZENAMENTO_CONFLITANTE', 'Os dados mudaram. Atualize e tente novamente.')


def _dict_row(cursor, row):
    return dict(zip((column[0] for column in cursor.description), row))


sqlite3.register_converter('json', json.loads)
sqlite3.register_converter('boolean', lambda value: bool(int(value)))
sqlite3.register_converter('timestamptz', lambda value: datetime.fromisoformat(value.decode()))
sqlite3.register_converter('date', lambda value: date.fromisoformat(value.decode()))


def _param(value):
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return json.dumps(list(value) if isinstance(value, (set, frozenset)) else value, ensure_ascii=False)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def projection() -> sqlite3.Connection:
    conn = sqlite3.connect(':memory:', check_same_thread=False, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = _dict_row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _tables(conn) -> dict[str, list[dict]]:
    names = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name <> 'sqlite_sequence' ORDER BY name").fetchall()
    return {r['name']: conn.execute(f'PRAGMA table_info("{r["name"]}")').fetchall() for r in names}


def _cell(value) -> str:
    if value is None:
        return r'\N'
    value = _param(value)
    if isinstance(value, bool):
        value = int(value)
    return str(value).replace('\\', '\\\\')


def encode(conn) -> bytes:
    """Export text CSVs without losing nulls, empty strings or leading zeros."""
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise unavailable()
    output = io.BytesIO()
    expanded = 0
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('manifest.json', json.dumps({'version': 1, 'schema_sha256': _SCHEMA_HASH}))
        for table, columns in _tables(conn).items():
            stream = io.StringIO(newline='')
            writer = csv.writer(stream)
            writer.writerow(c['name'] for c in columns)
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            if len(rows) > MAX_ROWS:
                raise unavailable()
            writer.writerows([_cell(row[c['name']]) for c in columns] for row in rows)
            content = stream.getvalue().encode()
            expanded += len(content)
            if expanded > MAX_EXPANDED_BYTES:
                raise unavailable()
            archive.writestr(f'{table}.csv', content)
    data = output.getvalue()
    if len(data) > MAX_BYTES:
        raise unavailable()
    return data


def decode(data: bytes) -> sqlite3.Connection:
    """Validate the complete archive before exposing its query projection."""
    conn = projection()
    try:
        if len(data) > MAX_BYTES:
            raise ValueError('snapshot too large')
        tables = _tables(conn)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            expected = {'manifest.json', *(f'{table}.csv' for table in tables)}
            members = archive.infolist()
            if len(members) != len(expected) or set(archive.namelist()) != expected:
                raise ValueError('unexpected members')
            if sum(member.file_size for member in members) > MAX_EXPANDED_BYTES:
                raise ValueError('snapshot expands beyond limit')
            manifest = json.loads(archive.read('manifest.json'))
            if manifest != {'version': 1, 'schema_sha256': _SCHEMA_HASH}:
                raise ValueError('unsupported schema')
            conn.execute('PRAGMA foreign_keys = OFF')
            for table in tables:
                conn.execute(f'DELETE FROM "{table}"')
            for table, columns in tables.items():
                with archive.open(f'{table}.csv') as member:
                    reader = csv.reader(io.TextIOWrapper(member, encoding='utf-8', newline=''))
                    if next(reader) != [c['name'] for c in columns]:
                        raise ValueError('invalid columns')
                    for index, row in enumerate(reader):
                        if index >= MAX_ROWS or len(row) != len(columns):
                            raise ValueError('invalid row')
                        values = [None if value == r'\N' else value.replace('\\\\', '\\') for value in row]
                        conn.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in columns)})', values)
            if conn.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('invalid references')
            conn.commit()
            conn.execute('PRAGMA foreign_keys = ON')
            # Exercise converters before a malformed value can reach a domain handler.
            for table in tables:
                conn.execute(f'SELECT * FROM "{table}"').fetchall()
        return conn
    except Exception:
        conn.close()
        raise unavailable() from None


class LocalSnapshot:
    """Development snapshots with a process lock and atomic replacement."""

    def __init__(self, path: str):
        self.path = Path(path)

    @contextmanager
    def _lock(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def read(self):
        try:
            with self.path.open('rb') as source:
                data = source.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise unavailable()
            return data, hashlib.sha256(data).hexdigest()
        except OSError:
            raise unavailable() from None

    def write(self, data: bytes, etag: str | None):
        with self._lock():
            current = self.read()[1] if self.path.exists() else None
            if current != etag:
                raise conflict()
            fd, name = tempfile.mkstemp(dir=self.path.parent)
            try:
                with os.fdopen(fd, 'wb') as target:
                    target.write(data)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(name, self.path)
                directory = os.open(self.path.parent, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                if os.path.exists(name):
                    os.unlink(name)


class S3Snapshot:
    """Conditional S3 publication through the SDK's task-role credential chain."""

    def __init__(self, uri: str, client=None):
        import boto3
        from botocore.config import Config
        parsed = urlsplit(uri)
        if parsed.scheme != 's3' or not parsed.netloc or not parsed.path.strip('/') or parsed.query or parsed.fragment:
            raise ValueError('expected s3://bucket/key')
        self.bucket, self.key = parsed.netloc, parsed.path.lstrip('/')
        self.client = client or boto3.client('s3', config=Config(
            connect_timeout=5, read_timeout=30, retries={'mode': 'standard', 'total_max_attempts': 3}))

    def read(self):
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self.key)
            body = response['Body']
            try:
                if response['ContentLength'] > MAX_BYTES:
                    raise unavailable()
                data = body.read(MAX_BYTES + 1)
            finally:
                body.close()
            if len(data) > MAX_BYTES:
                raise unavailable()
            return data, response['ETag']
        except Exception:
            raise unavailable() from None

    def write(self, data: bytes, etag: str | None):
        from botocore.exceptions import ClientError
        try:
            self.client.put_object(Bucket=self.bucket, Key=self.key, Body=data,
                                   ContentType='application/zip',
                                   **({'IfMatch': etag} if etag else {'IfNoneMatch': '*'}))
        except ClientError as exc:
            if exc.response['ResponseMetadata']['HTTPStatusCode'] in (409, 412):
                raise conflict() from None
            raise unavailable() from None
        except Exception:
            raise unavailable() from None


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    async def fetchone(self):
        return await _offload(self.cursor.fetchone)

    async def fetchall(self):
        return await _offload(self.cursor.fetchall)


class Connection:
    """Async access to a single transaction's disposable projection."""

    def __init__(self, raw):
        self.raw = raw

    async def execute(self, sql: str, params=()):
        return Cursor(await _offload(self.raw.execute, sql, tuple(_param(v) for v in params)))

    @asynccontextmanager
    async def transaction(self):
        # Publication belongs to the outer connection boundary, including all nested changes.
        yield self


class SnapshotStore:
    """One durable snapshot per transaction; stale writers cannot replace newer state."""

    def __init__(self, backend):
        self.backend = backend
        self.lock = asyncio.Lock()

    @classmethod
    def from_uri(cls, uri: str):
        return cls(S3Snapshot(uri) if uri.startswith('s3://') else LocalSnapshot(uri))

    async def initialize(self, conn):
        await _offload(self.backend.write, await _offload(encode, conn), None)

    @asynccontextmanager
    async def connection(self):
        async with self.lock:
            data, etag = await _offload(self.backend.read)
            raw = await _offload(decode, data)
            initial = raw.total_changes
            try:
                yield Connection(raw)
                if raw.total_changes != initial:
                    await _offload(raw.commit)
                    updated = await _offload(encode, raw)
                    await _offload(self.backend.write, updated, etag)
            finally:
                await _offload(raw.close)

    async def close(self):
        pass
