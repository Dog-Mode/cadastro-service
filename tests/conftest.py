"""Shared fixtures. Tests never read the real environment or an .env file."""

import asyncio
import sys

import pytest

from cadastro.settings import Settings


@pytest.fixture(scope="session")
def event_loop_policy():
    """psycopg's async driver does not run on Windows' default Proactor loop."""
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()

TOKEN_TESTE = "token-interno-de-teste"


@pytest.fixture
def settings() -> Settings:
    """Settings built in code, with fake secrets, so no test depends on the real key."""
    return Settings(
        anthropic_api_key="chave-falsa-de-teste",
        internal_service_token=TOKEN_TESTE,
        cadastro_database_url="postgresql://nao-usado-nos-testes",
        cadastro_llm_model_classifica="modelo-de-teste",
        cadastro_llm_model_extrai="modelo-de-teste",
    )


def headers(papel: str = "cadastrista", usuario: str = "u1", token: str = TOKEN_TESTE) -> dict:
    """Headers the gateway would forward for a user."""
    return {"X-Internal-Token": token, "X-User-Role": papel, "X-User-Id": usuario}


# ── PostgreSQL ───────────────────────────────────────────────────────────────
# Tests marked `db` need CADASTRO_TEST_DATABASE_URL (a disposable database; the `cadastro` schema is
# dropped and recreated). Without it they are skipped, never run against a real database.

import os  # noqa: E402

import psycopg  # noqa: E402
import pytest_asyncio  # noqa: E402

from cadastro.store.db import SCHEMA, aplicar_migracoes, criar_pool  # noqa: E402

URL_TESTE = os.environ.get("CADASTRO_TEST_DATABASE_URL", "").strip()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def pool_teste():
    """Fresh ``cadastro`` schema with every migration applied, shared by the session."""
    if not URL_TESTE:
        pytest.skip("CADASTRO_TEST_DATABASE_URL não definido")
    with psycopg.connect(URL_TESTE, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
    pool = await criar_pool(URL_TESTE, max_size=5)
    async with pool.connection() as conn:
        await aplicar_migracoes(conn)
    yield pool
    await pool.close()


_TABELAS_DADOS = (
    "outbox_evento, proposta_historico, proposta, lote_saneamento, vinculo_material, decisao, "
    "classificacao, execucao_etapa, pedido_resposta, pedido_anexo_campo, pedido, item_fora_pdm, "
    "evidencia, material_atributo, material, ncm_oficial, transformacao, flag, pdm_regra, "
    "pdm_substantivo, pdm_grupo, pdm_unidade, pdm_ncm, pdm_atributo, pdm_classe"
)


@pytest_asyncio.fixture(loop_scope="session")
async def banco(pool_teste):
    """Empty data tables before each test that uses the database."""
    async with pool_teste.connection() as conn:
        await conn.execute(f"TRUNCATE {_TABELAS_DADOS} RESTART IDENTITY CASCADE")
    return pool_teste
