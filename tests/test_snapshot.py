"""Durability, conflict and data-preservation checks for spreadsheet snapshots."""

import io
import json
import zipfile

import boto3
import pytest
import pytest_asyncio
from botocore.stub import Stubber

from cadastro.api.erros import ErroApi
from cadastro.store.snapshot import LocalSnapshot, S3Snapshot, SnapshotStore, decode, encode, projection

pytestmark = pytest.mark.asyncio(loop_scope='session')


@pytest_asyncio.fixture(loop_scope='session')
async def banco(tmp_path):
    store = SnapshotStore.from_uri(str(tmp_path / 'state.zip'))
    conn = projection()
    try:
        await store.initialize(conn)
    finally:
        conn.close()
    return store


async def test_restart_preserves_exact_values_and_csv_tables(banco):
    values = [None, '', '00123', r'\N', r'\\N', '=SUM(A1)', '1,25', '6206-2RSH', 'é\n"x"']
    async with banco.connection() as conn:
        for index, value in enumerate(values):
            await conn.execute('INSERT INTO pdm_unidade VALUES (?, ?)', (str(index), value))
    restarted = SnapshotStore(LocalSnapshot(str(banco.backend.path)))
    async with restarted.connection() as conn:
        rows = await (await conn.execute('SELECT descricao FROM pdm_unidade ORDER BY CAST(unidade AS INTEGER)')).fetchall()
    assert [row['descricao'] for row in rows] == values
    with zipfile.ZipFile(banco.backend.path) as archive:
        assert 'material.csv' in archive.namelist()
        assert all(name.endswith(('.csv', '.json')) for name in archive.namelist())


async def test_two_writers_reject_stale_publication_without_losing_first(banco):
    other = SnapshotStore(LocalSnapshot(str(banco.backend.path)))
    with pytest.raises(ErroApi) as failure:
        async with other.connection() as stale:
            await stale.execute("INSERT INTO pdm_unidade VALUES ('STALE', 'stale')")
            async with banco.connection() as fresh:
                await fresh.execute("INSERT INTO pdm_unidade VALUES ('FIRST', 'first')")
    assert failure.value.status == 409
    async with other.connection() as conn:
        assert await (await conn.execute('SELECT unidade FROM pdm_unidade')).fetchall() == [{'unidade': 'FIRST'}]


async def test_exception_rolls_back_whole_transaction(banco):
    before = banco.backend.read()[0]
    with pytest.raises(ValueError):
        async with banco.connection() as conn:
            await conn.execute("INSERT INTO pdm_unidade VALUES ('PC', 'piece')")
            raise ValueError('validation failed')
    assert banco.backend.read()[0] == before


async def test_failed_publication_never_changes_durable_state(banco, monkeypatch):
    before = banco.backend.read()[0]
    def fail(*args):
        raise OSError('simulated disk failure')
    monkeypatch.setattr(banco.backend, 'write', fail)
    with pytest.raises(OSError):
        async with banco.connection() as conn:
            await conn.execute("INSERT INTO pdm_unidade VALUES ('PC', 'piece')")
    assert banco.backend.read()[0] == before


async def test_missing_storage_is_not_initialized_by_read(tmp_path):
    store = SnapshotStore.from_uri(str(tmp_path / 'missing.zip'))
    with pytest.raises(ErroApi) as failure:
        async with store.connection():
            pytest.fail('must not expose an empty projection')
    assert failure.value.status == 503
    assert not store.backend.path.exists()


@pytest.mark.parametrize('damage', ['zip', 'schema', 'columns', 'foreign-key', 'extra', 'expanded'], ids=str)
async def test_corrupt_snapshots_fail_closed(damage, monkeypatch):
    from cadastro.store import snapshot
    conn = projection()
    try:
        raw = encode(conn)
    finally:
        conn.close()
    if damage == 'zip':
        raw = b'not an archive'
    elif damage == 'expanded':
        monkeypatch.setattr(snapshot, 'MAX_EXPANDED_BYTES', 10)
    else:
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(output, 'w') as target:
            for name in source.namelist():
                data = source.read(name)
                if damage == 'schema' and name == 'manifest.json':
                    data = json.dumps({'version': 999}).encode()
                if damage == 'columns' and name == 'material.csv':
                    data = b'wrong\n'
                if damage == 'foreign-key' and name == 'pdm_substantivo.csv':
                    data += b'NONEXISTENT,TEST\r\n'
                target.writestr(name, data)
            if damage == 'extra':
                target.writestr('../escape.csv', 'x')
        raw = output.getvalue()
    with pytest.raises(ErroApi) as failure:
        decode(raw)
    assert failure.value.status == 503


async def test_s3_uses_conditions_and_closes_bounded_body():
    client = boto3.client('s3', region_name='us-east-1', aws_access_key_id='fake', aws_secret_access_key='fake')
    backend = S3Snapshot('s3://test-bucket/cadastro/state.zip', client)
    body = io.BytesIO(b'zip')
    with Stubber(client) as stub:
        stub.add_response('get_object', {'Body': body, 'ContentLength': 3, 'ETag': 'old'},
                          {'Bucket': 'test-bucket', 'Key': 'cadastro/state.zip'})
        assert backend.read() == (b'zip', 'old')
        assert body.closed
        params = {'Bucket': 'test-bucket', 'Key': 'cadastro/state.zip', 'Body': b'new', 'ContentType': 'application/zip'}
        stub.add_response('put_object', {}, {**params, 'IfNoneMatch': '*'})
        backend.write(b'new', None)
        stub.add_client_error('put_object', 'PreconditionFailed', http_status_code=412,
                              expected_params={**params, 'IfMatch': 'old'})
        with pytest.raises(ErroApi) as failure:
            backend.write(b'new', 'old')
        assert failure.value.status == 409
        stub.assert_no_pending_responses()


async def test_s3_missing_key_is_unavailable():
    client = boto3.client('s3', region_name='us-east-1', aws_access_key_id='fake', aws_secret_access_key='fake')
    with Stubber(client) as stub:
        stub.add_client_error('get_object', 'NoSuchKey', http_status_code=404,
                              expected_params={'Bucket': 'test-bucket', 'Key': 'state.zip'})
        with pytest.raises(ErroApi) as failure:
            S3Snapshot('s3://test-bucket/state.zip', client).read()
        assert failure.value.status == 503


async def test_cancellation_waits_for_write_before_releasing_connection(banco, monkeypatch):
    import asyncio
    import threading
    started, release = threading.Event(), threading.Event()
    write = banco.backend.write
    def slow_write(*args):
        started.set()
        assert release.wait(5)
        write(*args)
    monkeypatch.setattr(banco.backend, 'write', slow_write)
    async def save():
        async with banco.connection() as conn:
            await conn.execute("INSERT INTO pdm_unidade VALUES ('PC', 'piece')")
    task = asyncio.create_task(save())
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert banco.lock.locked()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with banco.connection() as conn:
        assert (await (await conn.execute('SELECT count(*) AS n FROM pdm_unidade')).fetchone())['n'] == 1
