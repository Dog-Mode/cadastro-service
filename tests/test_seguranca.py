"""Internal token first, then forwarded identity; health stays public."""

import httpx
import pytest
from fastapi import APIRouter, Depends

from cadastro.api.seguranca import Identidade, exigir_papel
from cadastro.app import create_app
from conftest import TOKEN_TESTE, headers


@pytest.fixture
async def cliente(settings):
    app = create_app(settings)
    rota = APIRouter()

    @rota.get("/v1/teste/cadastrista")
    async def _cadastrista(i: Identidade = Depends(exigir_papel("cadastrista"))) -> dict:
        return {"papel": i.papel, "usuario": i.usuario_id}

    @rota.get("/v1/teste/servico")
    async def _servico(i: Identidade = Depends(exigir_papel("servico"))) -> dict:
        return {"servico": i.servico}

    app.include_router(rota)
    transporte = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transporte, base_url="http://t") as c:
        yield c


async def test_health_publico_sem_headers(cliente):
    resposta = await cliente.get("/health")
    assert resposta.status_code == 200
    assert resposta.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "hdrs, status, codigo",
    [
        pytest.param({}, 401, "TOKEN_INTERNO_INVALIDO", id="sem-nada"),
        pytest.param(
            {"X-User-Role": "cadastrista", "X-User-Id": "u1"},
            401,
            "TOKEN_INTERNO_INVALIDO",
            id="identidade-valida-sem-token",
        ),
        pytest.param(headers(token="errado"), 401, "TOKEN_INTERNO_INVALIDO", id="token-errado"),
        pytest.param({"X-Internal-Token": TOKEN_TESTE}, 401, "IDENTIDADE_AUSENTE", id="sem-papel"),
        pytest.param(headers(papel="admin"), 401, "IDENTIDADE_AUSENTE", id="papel-desconhecido"),
        pytest.param(headers(usuario=""), 401, "IDENTIDADE_AUSENTE", id="sem-usuario"),
        pytest.param(headers(papel="solicitante"), 401, "IDENTIDADE_AUSENTE", id="papel-removido"),
    ],
)
async def test_rejeicoes(cliente, hdrs, status, codigo):
    resposta = await cliente.get("/v1/teste/cadastrista", headers=hdrs)
    assert resposta.status_code == status
    assert resposta.json()["erro"]["codigo"] == codigo


async def test_cadastrista_aceito(cliente):
    resposta = await cliente.get("/v1/teste/cadastrista", headers=headers())
    assert resposta.status_code == 200
    assert resposta.json() == {"papel": "cadastrista", "usuario": "u1"}


def _servico(nome: str | None) -> dict:
    h = {"X-Internal-Token": TOKEN_TESTE, "X-User-Role": "servico"}
    if nome is not None:
        h["X-Service-Name"] = nome
    return h


async def test_servico_busca_aceito_so_na_rota_dele(cliente):
    assert (await cliente.get("/v1/teste/servico", headers=_servico("worker-service"))).status_code == 200
    proibido = await cliente.get("/v1/teste/cadastrista", headers=_servico("worker-service"))
    assert proibido.status_code == 403


@pytest.mark.parametrize("nome", [None, "outro-service"], ids=["sem-nome", "servico-desconhecido"])
async def test_servico_sem_nome_valido(cliente, nome):
    resposta = await cliente.get("/v1/teste/servico", headers=_servico(nome))
    assert resposta.status_code == 403


async def test_delete_nao_existe(cliente):
    resposta = await cliente.delete("/v1/teste/cadastrista", headers=headers())
    assert resposta.status_code == 405
    assert resposta.json()["erro"]["codigo"] == "METODO_NAO_SUPORTADO"
