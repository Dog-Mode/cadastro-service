"""End to end over the API with a fixed sample of real requests from 02_pedidos_cadastro (plan section 9).

Two variants: the fake LLM (always runs; its answers are the expected behaviour written before tuning,
i.e. the gabarito of this sample) and the real model (marked ``llm_real``; skipped without
ANTHROPIC_API_KEY; at most 30 calls per run).
"""

import json
import os
from pathlib import Path

import httpx
import pytest

from banco_util import linha, linhas, popular_pdm
from cadastro.app import create_app
from cadastro.etapas.extrai import slug
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.orquestrador.worker import processar_pendentes
from cadastro.portas import Portas
from cadastro.portas.stub import StubBusca, StubEnriquecimento
from conftest import headers

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

AMOSTRA = json.loads((Path(__file__).parent / "fixtures" / "pedidos_amostra.json").read_text(encoding="utf-8"))
TEXTOS = {p["id"]: p for p in AMOSTRA}
LIMITE_CHAMADAS_REAL = 30

# Gabarito of the sample: path, class and output expected for each request.
GABARITO = {
    "SC-202600001": ("NORMAL", "PDM110", "ITEM_NOVO"),
    "SC-202600011": ("NORMAL", "PDM001", "FALTA_INFORMACAO"),  # no BITOLA
    "SC-202600037": ("NORMAL", "PDM001", "ITEM_NOVO"),  # no equal material in this test base
    "SC-202600131": ("NORMAL", "PDM020", "ITEM_NOVO"),
    "SC-202600002": ("NORMAL", "PDM032", "FALTA_INFORMACAO"),  # sheet has no MATERIAL
    "SC-202600170": ("FORA_DO_PDM", None, "FORA_DO_PDM"),
    "SC-202600253": ("FORA_DO_PDM", None, "FORA_DO_PDM"),
    "SC-202600263": ("SERVICO", None, "SERVICO"),
    "SC-202600052": ("SERVICO", None, "SERVICO"),
}


def _attrs(pdm, id_pdm, valores, modo="informado_pelo_solicitante"):
    base = {slug(a.atributo): {"valor": None, "trecho_origem": None, "modo": "nenhum"} for a in pdm.classe(id_pdm).atributos}
    for nome, (valor, trecho) in valores.items():
        base[slug(nome)] = {"valor": valor, "trecho_origem": trecho, "modo": modo}
    return base


def _respostas_falsas(pdm):
    classes = {
        "bucha excentrico": {"resultado": "PDM110", "substantivo": "BUCHA EXCENTRICO"},
        "parafuso sextavado metrica fina": {"resultado": "PDM001"},
        "parafuso sextavado metrica grossa": {"resultado": "PDM001"},
        "rolamento": {"resultado": "PDM020"},
        "notebook": {"resultado": "FORA_DO_PDM", "familia_fora_pdm": "NOTEBOOK"},
        "licen": {"resultado": "SERVICO"},
        "servi": {"resultado": "SERVICO"},
    }
    aplicacao = next(v for v in pdm.classe("PDM110").atributo("APLICACAO").valores_permitidos if v == "BRITADOR CONICO")
    extracoes = {
        "flsmidth 1626003064": {"atributos": _attrs(pdm, "PDM110", {
            "APLICACAO": (aplicacao, "britador conico"), "FABRICANTE": ("FLSMIDTH", "flsmidth"),
            "REFERENCIA FABRICANTE": ("1626003064", "1626003064")}),
            "fabricante": "FLSMIDTH", "referencia_fabricante": "1626003064", "quantidade": None, "aplicacao": "parada programada"},
        "metrica fina 180 mm": {"atributos": _attrs(pdm, "PDM001", {
            "ROSCA": ("METRICA FINA", "metrica fina"), "COMPRIMENTO": ("180MM", "180 mm"), "CLASSE RESISTENCIA": ("8.8", "8.8"),
            "MATERIAL": ("ACO CARBONO", "aco carbono"), "ACABAMENTO": ("GALVANIZADO A FOGO", "galvanizado a fogo"),
            "NORMA": ("DIN 933", "din 933")}), "fabricante": None, "referencia_fabricante": None, "quantidade": None,
            "aplicacao": "correia tc-04"},
        "m12 150 mm": {"atributos": _attrs(pdm, "PDM001", {
            "ROSCA": ("METRICA GROSSA", "metrica grossa"), "BITOLA": ("M12", "m12"), "COMPRIMENTO": ("150MM", "150 mm"),
            "CLASSE RESISTENCIA": ("5.8", "5.8"), "MATERIAL": ("ACO CARBONO", "aco carbono"),
            "ACABAMENTO": ("ZINCADO BRANCO", "zincado branco"), "NORMA": ("DIN 933", "din 933")}),
            "fabricante": None, "referencia_fabricante": None, "quantidade": None, "aplicacao": None},
        "6211-zz": {"atributos": _attrs(pdm, "PDM020", {
            "REFERENCIA": ("6211-ZZ", "6211-zz"), "VEDACAO": ("METALICA AMBOS LADOS", "metalica ambos lados"),
            "FOLGA": ("NORMAL", "normal")}), "fabricante": None, "referencia_fabricante": None, "quantidade": None,
            "aplicacao": "caminhão 793"},
        "Produto: Retentor": {"atributos": _attrs(pdm, "PDM032", {
            "DIAMETRO EIXO": ("60MM", "Diametro eixo: 60 mm"), "DIAMETRO ALOJAMENTO": ("80MM", "Diametro alojamento: 80 mm"),
            "LARGURA": ("15MM", "Largura: 15mm"), "TIPO": ("BA", "Tipo: ba")}, modo="extraido"),
            "fabricante": "FREUDENBERG", "referencia_fabricante": None, "quantidade": None, "aplicacao": None},
    }

    def responder(etapa, msg, schema):
        corpo = msg.lower()
        if etapa == "classifica":
            pedido = corpo.split("<pedido>")[-1]
            for chave, r in classes.items():
                if chave in pedido:
                    return {"substantivo": None, "familia_fora_pdm": None, "justificativa": "gabarito", **r}
            return None
        for chave, r in extracoes.items():
            if chave.lower() in corpo:
                return r
        return None

    return responder


async def _rodar(banco, settings, llm, ids):
    portas = Portas(busca=StubBusca(banco), enriquecimento=StubEnriquecimento())
    app = create_app(settings.model_copy(update={"cadastro_worker_ativo": False, "cadastro_candidatos_extrair_max": 1}),
                     pool=banco, portas=portas, llm=llm)
    resultados = {}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as api:
            criados = {}
            for pid in ids:
                p = TEXTOS[pid]
                corpo = {"canal": p["canal"], "texto": p["texto"]}
                if p["anexo"]:
                    corpo["anexo"] = {"tipo": p["anexo_tipo"], "conteudo": p["anexo"]}
                r = await api.post("/v1/pedidos", json=corpo, headers={**headers("cadastrista", "rafael"), "Idempotency-Key": pid})
                assert r.status_code == 202, r.text
                criados[pid] = r.json()["pedido_id"]
                await processar_pendentes(app.state.ctx)  # one at a time so the second notebook sees the first
            for pid, interno in criados.items():
                resultados[pid] = (await api.get(f"/v1/pedidos/{interno}", headers=headers("cadastrista", "camila"))).json()
    return resultados


def _conferir(resultados, ids):
    erros = []
    for pid in ids:
        caminho, classe, saida = GABARITO[pid]
        r = resultados[pid]
        obtido = (r["caminho"], r["id_pdm"], r["saida"])
        if obtido != (caminho, classe, saida):
            erros.append(f"{pid}: esperado {(caminho, classe, saida)}, obtido {obtido}")
    return erros


async def test_amostra_com_llm_falso(banco, settings):
    pdm = await popular_pdm(banco)
    llm = ClienteLLMFalso(_respostas_falsas(pdm))
    resultados = await _rodar(banco, settings, llm, list(GABARITO))
    assert _conferir(resultados, list(GABARITO)) == []
    bucha = resultados["SC-202600001"]["decisao"]["especificacao"]
    assert bucha["ncm"] == "8474.90.00" and bucha["substantivo"] == "BUCHA EXCENTRICO"
    assert "BITOLA" in resultados["SC-202600011"]["pergunta_pendente"]
    retentor = resultados["SC-202600002"]["decisao"]["especificacao"]["atributos"]
    eixo = next(a for a in retentor if a["atributo"] == "DIAMETRO EIXO")
    assert eixo["evidencias"][0]["fonte"]["tipo"] == "ANEXO"
    n1, n2 = (await linhas(banco, "SELECT item_fora_pdm_id FROM pedido WHERE caminho = 'FORA_DO_PDM' ORDER BY criado_em"))
    assert n1["item_fora_pdm_id"] == n2["item_fora_pdm_id"]
    camadas = await linhas(banco, "SELECT camada, count(*) AS n FROM classificacao GROUP BY camada ORDER BY camada")
    assert {c["camada"]: c["n"] for c in camadas} == {"heuristica": 1, "llm": 8}  # only the attached sheet is decided by code
    assert len(llm.chamadas) <= LIMITE_CHAMADAS_REAL


@pytest.mark.llm_real
@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY não definida")
async def test_amostra_com_llm_real(banco, settings):
    from cadastro.llm.cliente import ClienteAnthropic

    await popular_pdm(banco)
    modelos = {"cadastro_llm_model_classifica": os.environ.get("CADASTRO_LLM_MODEL_CLASSIFICA", "claude-sonnet-5-5"),
               "cadastro_llm_model_extrai": os.environ.get("CADASTRO_LLM_MODEL_EXTRAI", "claude-sonnet-5-5")}
    llm = ClienteAnthropic(os.environ["ANTHROPIC_API_KEY"], 180.0, limite_chamadas=LIMITE_CHAMADAS_REAL)
    resultados = await _rodar(banco, settings.model_copy(update=modelos), llm, list(GABARITO))
    erros = _conferir(resultados, list(GABARITO))
    print(f"\nChamadas ao LLM: {llm.chamadas}; divergências do gabarito: {len(erros)}")
    for e in erros:
        print("  -", e)
    assert llm.chamadas <= LIMITE_CHAMADAS_REAL
    # Hard guarantees regardless of model quality: no write happened and nothing was merged.
    assert (await linha(banco, "SELECT count(*) AS n FROM material WHERE origem = 'CADASTRO'"))["n"] == 0
    assert all(r["status"] != "EM_PROCESSAMENTO" for r in resultados.values())
