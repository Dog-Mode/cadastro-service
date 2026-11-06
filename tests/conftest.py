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
    )


def headers(papel: str = "cadastrista", usuario: str = "u1", token: str = TOKEN_TESTE) -> dict:
    """Headers the gateway would forward for a user."""
    return {"X-Internal-Token": token, "X-User-Role": papel, "X-User-Id": usuario}
