"""Shared fixtures. Tests never read the real environment or an .env file."""

import pytest

from cadastro.settings import Settings


TOKEN_TESTE = "token-interno-de-teste"


@pytest.fixture
def settings() -> Settings:
    """Settings built in code, with fake secrets, so no test depends on the real key."""
    return Settings(
        anthropic_api_key="chave-falsa-de-teste",
        internal_service_token=TOKEN_TESTE,
        cadastro_storage_uri="unused-test-snapshot.zip",
        cadastro_llm_model_classifica="modelo-de-teste",
        cadastro_llm_model_extrai="modelo-de-teste",
    )


def headers(papel: str = "cadastrista", usuario: str = "u1", token: str = TOKEN_TESTE) -> dict:
    """Headers the gateway would forward for a user."""
    return {"X-Internal-Token": token, "X-User-Role": papel, "X-User-Id": usuario}


import pytest_asyncio

from cadastro.store.snapshot import SnapshotStore, projection


@pytest_asyncio.fixture(loop_scope="session")
async def banco(tmp_path):
    """Fresh durable CSV snapshot; all pipeline tests run without a database server."""
    store = SnapshotStore.from_uri(str(tmp_path / "cadastro.zip"))
    conn = projection()
    try:
        await store.initialize(conn)
    finally:
        conn.close()
    return store
