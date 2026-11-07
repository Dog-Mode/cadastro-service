"""Ports to the worker-service: HTTP client degradation and the local stub."""

import json

import httpx
import pytest

from cadastro.portas.http import ClienteBuscaHttp
from cadastro.portas.modelos import RequisicaoBusca, RequisicaoEnriquecimento, RequisicaoExemplos
from cadastro.portas.stub import StubBusca, StubEnriquecimento
from cadastro.validacao.allowlist import carregar_allowlist
from fabricas import attr, spec


def _cliente(handler):
    return ClienteBuscaHttp("http://busca", "tok", 1.0, 1.0, transport=httpx.MockTransport(handler))


_REQ = RequisicaoBusca(especificacao=spec("PDM040", {"CONEXAO": "ROSCA NPT"}))


async def test_cliente_envia_token_traceparent_e_le_resposta():
    vistos = []

    def handler(request: httpx.Request) -> httpx.Response:
        vistos.append(request)
        return httpx.Response(200, json={
            "busca_completa": True,
            "modos_executados": ["EXATA", "PALAVRAS_CHAVE", "SEMANTICA"],
            "candidatos": [{"tipo_registro": "MATERIAL", "chave": "1", "score": 0.9,
                            "tipos_match": ["SEMANTICA"], "campo_novo_ignorado": 1}],
        })

    r = await _cliente(handler).similares(_REQ, traceparent="00-abc-def-01")
    assert r.busca_completa and r.candidatos[0].chave == "1"
    assert vistos[0].headers["X-Internal-Token"] == "tok"
    assert vistos[0].headers["traceparent"] == "00-abc-def-01"
    assert json.loads(vistos[0].content)["especificacao"]["id_pdm"] == "PDM040"


async def test_cliente_repete_e_degrada_para_busca_incompleta():
    chamadas = []

    def handler(request):
        chamadas.append(1)
        return httpx.Response(503)

    r = await _cliente(handler).similares(_REQ)
    assert len(chamadas) == 3
    assert r.busca_completa is False and r.candidatos == []


async def test_cliente_nao_repete_erro_4xx():
    chamadas = []

    def handler(request):
        chamadas.append(1)
        return httpx.Response(400)

    assert (await _cliente(handler).similares(_REQ)).busca_completa is False
    assert len(chamadas) == 1


async def test_cliente_falha_de_rede_degrada_todas_as_chamadas():
    def handler(request):
        raise httpx.ConnectError("sem rede")

    c = _cliente(handler)
    assert (await c.similares(_REQ)).busca_completa is False
    assert await c.exemplos(RequisicaoExemplos(id_pdm="PDM040", texto_normalizado="X")) == []
    enr = await c.enriquecer(RequisicaoEnriquecimento(id_pdm="PDM020", atributos_faltantes=["LARGURA"]))
    assert enr.resultados == [] and enr.nao_encontrados == ["LARGURA"]


async def test_cliente_resposta_invalida_degrada():
    c = _cliente(lambda r: httpx.Response(200, json={"x": 1}))
    assert (await c.similares(_REQ)).busca_completa is False


async def test_stub_enriquecimento_nao_encontra_nada():
    req = RequisicaoEnriquecimento(id_pdm="PDM020", atributos_faltantes=["A", "B"])
    assert (await StubEnriquecimento().enriquecer(req)).nao_encontrados == ["A", "B"]


@pytest.mark.parametrize(
    "conteudo, esperado",
    [
        ("dominios:\n  - dominio: NSK.com\n  - dominio: hydac.com\n", frozenset({"nsk.com", "hydac.com"})),
        ("isto: [nao e allowlist", None),
    ],
    ids=["valida", "yaml-invalido"],
)
def test_allowlist(tmp_path, conteudo, esperado):
    p = tmp_path / "allow.yaml"
    p.write_text(conteudo, encoding="utf-8")
    assert carregar_allowlist(str(p)) == esperado


def test_allowlist_ausente():
    assert carregar_allowlist("") is None
    assert carregar_allowlist("/nao/existe.yaml") is None


# ── Stub search against the database ─────────────────────────────────────────

_MATERIAIS = [
    ("10293847", "VALVULA ESFERA 2POL INOX 316 ROSCA NPT", "PDM040", None, "ATIVO"),
    ("20384756", "VALVULA ESFERA 2POL AISI 316 NPT", "PDM040", None, "ATIVO"),
    ("30000001", "VALVULA ESFERA 1POL ACO CARBONO FLANGE", "PDM040", None, "BLOQUEADO"),
    ("40000001", "ROLAMENTO RIGIDO ESFERAS 6206-2RSH SKF", "PDM020", "6206-2RSH", "ATIVO"),
    ("40000002", "ROLAMENTO RIGIDO ESFERAS 6206-2Z SKF", "PDM020", "6206-2Z", "ATIVO"),
    ("50000001", "NOTEBOOK 16GB RAM", None, None, "ATIVO"),
]


async def _popular(pool):
    async with pool.connection() as conn:
        for codigo, desc, id_pdm, ref, status in _MATERIAIS:
            await conn.execute(
                "INSERT INTO material (codigo, descricao_longa, texto_busca, id_pdm, referencia_fabricante, "
                "status, origem) VALUES (%s, %s, %s, %s, %s, %s, 'BASE_LEGADA')",
                (codigo, desc, desc, id_pdm, ref, status),
            )
        for pid, texto in (("P1", "notebook 16gb ram para o técnico"), ("P2", "cadeira giratória")):
            await conn.execute(
                "INSERT INTO pedido (id, origem, canal, texto_original, status, caminho) "
                "VALUES (%s, 'API', 'PORTAL', %s, 'NA_FILA_CADASTRISTA', 'FORA_DO_PDM')",
                (pid, texto),
            )




@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_stub_valvula_por_palavras_chave(banco):
    await _popular(banco)
    s = spec("PDM040", [attr("CONEXAO", "ROSCA NPT")], texto_original="valv esf 2 aisi 316 npt",
             texto_normalizado="VALV ESF 2 AISI 316 NPT")
    r = await StubBusca(banco).similares(RequisicaoBusca(especificacao=s))
    assert r.busca_completa and "SEMANTICA" not in r.modos_executados
    assert {c.chave for c in r.candidatos} == {"10293847", "20384756"}  # the blocked one is not returned


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_stub_referencia_exata_preserva_sufixo(banco):
    await _popular(banco)
    s = spec("PDM020", [attr("REFERENCIA", "6206-2RSH")], texto_normalizado="ROLAMENTO 6206-2RSH")
    r = await StubBusca(banco).similares(RequisicaoBusca(especificacao=s))
    assert [c.chave for c in r.candidatos if "EXATA_REFERENCIA" in c.tipos_match] == ["40000001"]


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_stub_fora_do_pdm_busca_pedidos_abertos(banco):
    await _popular(banco)
    s = spec(None, {}, pedido_id="P9", familia_fora_pdm="NOTEBOOK",
             texto_original="Notebook 16GB RAM para o técnico", texto_normalizado="NOTEBOOK 16GB RAM PARA O TECNICO")
    r = await StubBusca(banco).similares(RequisicaoBusca(especificacao=s, escopo=["BASE", "PEDIDOS_ABERTOS"]))
    por_chave = {c.chave: c for c in r.candidatos}
    assert por_chave["P1"].tipos_match == ["EXATA_TEXTO"]
    assert "50000001" in por_chave and "P2" not in por_chave


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_stub_exemplos_excluem_reservados(banco):
    await _popular(banco)
    req = RequisicaoExemplos(id_pdm="PDM040", texto_normalizado="X", excluir_chaves=["10293847"])
    assert [e.codigo for e in await StubBusca(banco).exemplos(req)] == ["20384756"]
