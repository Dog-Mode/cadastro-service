"""Durability, atomicity, concurrency and bounded archive recovery without cloud credentials."""

import asyncio
import io
import threading
import zipfile
from datetime import UTC, datetime

import pytest

from cadastro.api.erros import ErroApi
from cadastro.store.csv_store import (
    CsvPool,
    SnapshotStorage,
    decode,
    encode,
    projection,
)


class ClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class S3:
    def __init__(self):
        self.data, self.version, self.calls = None, 0, []
        self.lock, self.barrier, self.fail = threading.Lock(), None, False

    def get_object(self, **kw):
        with self.lock:
            if self.data is None:
                raise ClientError("NoSuchKey")
            if kw.get("IfNoneMatch") == str(self.version):
                raise ClientError("304")
            return {
                "Body": io.BytesIO(self.data),
                "ContentLength": len(self.data),
                "ETag": str(self.version),
            }

    def put_object(self, **kw):
        if self.barrier:
            self.barrier.wait(timeout=10)
        with self.lock:
            if self.fail:
                raise OSError("storage unavailable")
            if (kw.get("IfNoneMatch") == "*" and self.data is not None) or (
                "IfMatch" in kw and kw["IfMatch"] != str(self.version)
            ):
                raise ClientError("PreconditionFailed")
            assert kw["ServerSideEncryption"] == "AES256"
            self.data, self.version = kw["Body"], self.version + 1
            self.calls.append(kw)
            return {"ETag": str(self.version)}


async def insert(pool, code):
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO material (codigo,status,origem) VALUES (%s,'ATIVO','CADASTRO')",
            (code,),
        )


async def codes(pool):
    async with pool.connection() as conn:
        return [
            r["codigo"]
            for r in await (
                await conn.execute("SELECT codigo FROM material ORDER BY codigo")
            ).fetchall()
        ]


@pytest.mark.asyncio
async def test_file_restart_and_read_only_does_not_republish(tmp_path):
    uri = (tmp_path / "private" / "estado.zip").as_uri()
    first = await CsvPool(SnapshotStorage(uri)).open()
    await insert(first, "000123")
    before = first.storage.path.read_bytes()
    assert await codes(first) == ["000123"]
    assert first.storage.path.read_bytes() == before
    await first.close()
    second = await CsvPool(SnapshotStorage(uri)).open()
    assert await codes(second) == ["000123"]
    assert not list(tmp_path.rglob("*.sqlite"))
    await second.close()


@pytest.mark.asyncio
async def test_publication_failure_rolls_back_material_and_outbox():
    s3 = S3()
    s3.fail = True
    pool = await CsvPool(SnapshotStorage("s3://test/cadastro/estado.zip", s3)).open()
    with pytest.raises(ErroApi) as error:
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO material (codigo,status,origem) VALUES ('001','ATIVO','CADASTRO')"
            )
            await conn.execute(
                "INSERT INTO outbox_evento (tipo,chave,versao,dados) VALUES ('material.criado','001',1,'{}')"
            )
    assert error.value.status == 503 and s3.data is None
    assert await codes(pool) == []
    async with pool.connection() as conn:
        assert (
            await (
                await conn.execute("SELECT count(*) AS n FROM outbox_evento")
            ).fetchone()
        )["n"] == 0
    await pool.close()


@pytest.mark.asyncio
async def test_two_tasks_conflict_and_reload_winning_snapshot():
    s3 = S3()
    a = await CsvPool(SnapshotStorage("s3://test/cadastro/estado.zip", s3)).open()
    b = await CsvPool(SnapshotStorage("s3://test/cadastro/estado.zip", s3)).open()
    s3.barrier = threading.Barrier(2)
    results = await asyncio.gather(
        insert(a, "001"), insert(b, "002"), return_exceptions=True
    )
    assert sum(r is None for r in results) == 1
    rejected = next(r for r in results if isinstance(r, ErroApi))
    assert rejected.status == 409
    s3.barrier = None
    assert await codes(a) == await codes(b)
    assert len(await codes(a)) == 1
    await a.close()
    await b.close()


def test_typed_roundtrip_preserves_original_json_and_dates():
    db = projection()
    now = datetime.now(UTC)
    db.execute(
        "INSERT INTO material (codigo,status,origem,criado_em) VALUES ('001','ATIVO','CADASTRO',?)",
        (now.isoformat(),),
    )
    db.execute(
        "INSERT INTO outbox_evento (tipo,chave,versao,dados) VALUES ('material.criado','001',1,?)",
        ('{"datetime":"literal", "zero":"001", "texto":"ação;\\nlinha"}',),
    )
    restored = decode(encode(db))
    assert restored.execute("SELECT criado_em FROM material").fetchone()[0] == now
    assert (
        restored.execute("SELECT dados FROM outbox_evento").fetchone()[0]["zero"]
        == "001"
    )
    assert (
        restored.execute("SELECT dados FROM outbox_evento").fetchone()[0]["datetime"]
        == "literal"
    )
    restored.close()
    db.close()


def test_corrupt_archive_and_expansion_limit_rejected(monkeypatch):
    db = projection()
    valid = encode(db)
    db.close()
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(valid)) as source,
        zipfile.ZipFile(out, "w") as target,
    ):
        for name in source.namelist():
            target.writestr(
                name, b"broken" if name == "material.csv" else source.read(name)
            )
    with pytest.raises(ValueError):
        decode(out.getvalue())
    monkeypatch.setattr("cadastro.store.csv_store.MAX_EXPANDED", 8)
    with pytest.raises(ValueError, match="limits"):
        decode(valid)


def test_local_stale_write_and_original_prefix_rejected(tmp_path):
    storage = SnapshotStorage((tmp_path / "estado.zip").as_uri())
    etag = storage.write(b"first", None)
    with pytest.raises(ErroApi):
        storage.write(b"stale", None)
    assert storage.read() == (b"first", etag)
    for prefix in ("arquivos_originais", "arquivos_sanitizados", "agent_logs"):
        with pytest.raises(ValueError):
            SnapshotStorage(f"s3://test/{prefix}/estado.zip")
