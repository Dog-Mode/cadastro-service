"""Real loopback HTTP smoke over disposable PostgreSQL and explicitly scripted LLM responses."""

import asyncio
import json
import logging
import os
from pathlib import Path
import socket
import sys

import httpx
import psycopg
import uvicorn

# Reuse the declared test corpus; never manufacture a quality benchmark from this smoke.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from banco_util import inserir_material, popular_pdm
from conftest import headers
from test_orquestrador import VALVULA_TEXTO, _resposta_extrai, _responder, _valvula_attrs
from cadastro.app import create_app
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.orquestrador.worker import processar_pendentes
from cadastro.settings import Settings
from cadastro.store.db import aplicar_migracoes, criar_pool

logger = logging.getLogger(__name__)


async def main():
    """Recreate only the explicitly configured test database schema and exercise the actual socket."""
    url = os.environ.get('CADASTRO_TEST_DATABASE_URL', '')
    if not url:
        raise RuntimeError('Set CADASTRO_TEST_DATABASE_URL to a disposable database; its cadastro schema is recreated')
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute('DROP SCHEMA IF EXISTS cadastro CASCADE')
        connection.execute('CREATE SCHEMA cadastro')
    pool = await criar_pool(url)
    server, task, sock = None, None, None
    try:
        async with pool.connection() as conn:
            await aplicar_migracoes(conn)
        pdm = await popular_pdm(pool)
        await inserir_material(pool, '10293847', VALVULA_TEXTO.upper(), 'PDM040',
                              {name: value for name, (value, _) in _valvula_attrs(pdm).items()})
        settings = Settings(anthropic_api_key='fake-offline', internal_service_token='token-interno-de-teste',
            cadastro_database_url=url, cadastro_llm_model_classifica='fake', cadastro_llm_model_extrai='fake',
            cadastro_worker_ativo=False)
        llm = ClienteLLMFalso(_responder(pdm, {
            VALVULA_TEXTO: _resposta_extrai(pdm, 'PDM040', _valvula_attrs(pdm))}))
        app = create_app(settings, pool=pool, llm=llm)
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        address = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError('HTTP server stopped before startup')
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=address) as client:
            health = await client.get('/health')
            denied = await client.get('/v1/filas/ITEM_NOVO')
            created = await client.post('/v1/pedidos', headers=headers(),
                                        json={'canal': 'PORTAL', 'texto': VALVULA_TEXTO})
            assert health.status_code == 200 and denied.status_code == 401
            assert created.status_code == 202, created.text
            await processar_pendentes(app.state.ctx)
            result = await client.get('/v1/pedidos/' + created.json()['pedido_id'], headers=headers())
            assert result.status_code == 200 and result.json()['saida'] == 'JA_EXISTE', result.text
            logger.info('HTTP verification %s', json.dumps({'health': 200, 'unauthorized': 401,
                'intake': 202, 'outcome': result.json()['saida'], 'code': '10293847',
                'provider': 'scripted LLM; native Rag-Tools LSA/BM25; real PostgreSQL/socket'}))
    finally:
        if server:
            server.should_exit = True
        if task:
            await task
        if sock:
            sock.close()
        await pool.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
