"""Orchestrator: the three paths, failure handling, the queue and resume (plan section 6)."""

import asyncio

import pytest

from banco_util import inserir_material, inserir_pedido, linha, linhas, popular_pdm
from cadastro.etapas.extrai import slug
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.normaliza.classe import HeuristicaClasse
from cadastro.orquestrador.pipeline import Contexto, processar_pedido
from cadastro.orquestrador.worker import processar_pendentes, reivindicar
from cadastro.portas import Portas
from cadastro.portas.modelos import RespostaBusca
from cadastro.portas.stub import StubBusca, StubEnriquecimento

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

VALVULA_TEXTO = "valvula esfera 2pol 800# inox forjado a182 f316 rosca npt passagem plena sede ptfe alavanca"
VALVULA_BASE = "VALVULA ESFERA 2POL 800# ACO INOX FORJADO A182 F316 ROSCA NPT PLENA PTFE ALAVANCA"


def _valvula_attrs(pdm):
    material = next(v for v in pdm.classe("PDM040").atributo("MATERIAL CORPO").valores_permitidos if "F316" in v)
    return {
        "DIAMETRO NOMINAL": ("2POL", "2pol"),
        "CLASSE PRESSAO": ("800#", "800#"),
        "MATERIAL CORPO": (material, "inox forjado a182 f316"),
        "CONEXAO": ("ROSCA NPT", "rosca npt"),
        "PASSAGEM": ("PLENA", "plena"),
        "VEDACAO SEDE": ("PTFE", "ptfe"),
        "ACIONAMENTO": ("ALAVANCA", "alavanca"),
    }


def _resposta_extrai(pdm, id_pdm, valores: dict, modo="informado_pelo_solicitante"):
    atributos = {slug(a.atributo): {"valor": None, "trecho_origem": None, "modo": "nenhum"}
                 for a in pdm.classe(id_pdm).atributos}
    for nome, (valor, trecho) in valores.items():
        atributos[slug(nome)] = {"valor": valor, "trecho_origem": trecho, "modo": modo}
    return {"atributos": atributos, "fabricante": None, "referencia_fabricante": None, "quantidade": None, "aplicacao": None}


def _responder(pdm, extracoes: dict | None = None, falha_classifica: bool = False):
    """Fake LLM: SERVICO for licences, FORA_DO_PDM for notebooks, scripted extractions by text marker."""

    def _f(etapa, msg, schema):
        if etapa == "classifica":
            if falha_classifica:
                return None
            corpo = msg.lower()
            if "licen" in corpo:
                return {"resultado": "SERVICO", "substantivo": None, "familia_fora_pdm": None, "justificativa": "s"}
            if "notebook" in corpo:
                return {"resultado": "FORA_DO_PDM", "substantivo": None, "familia_fora_pdm": "notebook", "justificativa": "f"}
            return None
        for marcador, resposta in (extracoes or {}).items():
            if marcador in msg:
                return resposta
        return None

    return _f


async def _ctx(pool, settings, responder, busca=None):
    pdm = await popular_pdm(pool)
    llm = ClienteLLMFalso(responder(pdm))
    portas = Portas(busca=busca or StubBusca(pool), enriquecimento=StubEnriquecimento())
    return Contexto(pool=pool, settings=settings, pdm=pdm, heuristica=HeuristicaClasse(pdm), llm=llm,
                    portas=portas, allowlist=None), llm


async def test_servico_volta_ao_solicitante(banco, settings):
    ctx, llm = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    await inserir_pedido(banco, "P1", "licença de software de cad por 12 meses")
    assert await processar_pendentes(ctx) == 1
    p = await linha(banco, "SELECT status, caminho, saida FROM pedido WHERE id = 'P1'")
    assert (p["status"], p["caminho"], p["saida"]) == ("DEVOLVIDO", "SERVICO", "SERVICO")
    c = await linha(banco, "SELECT camada, resultado FROM classificacao WHERE chave = 'P1'")
    assert (c["camada"], c["resultado"]) == ("llm", "SERVICO")
    assert [e for e, _ in llm.chamadas] == ["classifica"]  # nothing after CLASSIFICA


async def test_fora_do_pdm_agrupa_itens_e_publica_evento(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    await inserir_pedido(banco, "N1", "notebook 16gb ram para o técnico de automação")
    await processar_pendentes(ctx)
    await inserir_pedido(banco, "N2", "Notebook 16GB RAM para o técnico de automação")
    await processar_pendentes(ctx)
    ps = await linhas(banco, "SELECT id, status, fila, item_fora_pdm_id FROM pedido ORDER BY id")
    assert [(p["status"], p["fila"]) for p in ps] == [("NA_FILA_CADASTRISTA", "SEM_PDM")] * 2
    assert ps[0]["item_fora_pdm_id"] == ps[1]["item_fora_pdm_id"]  # 2 requests, 1 distinct item
    eventos = await linhas(banco, "SELECT tipo, chave, dados FROM outbox_evento ORDER BY evento_id")
    assert [(e["tipo"], e["chave"]) for e in eventos] == [("pedido.aberto", "N1"), ("pedido.aberto", "N2")]
    assert eventos[0]["dados"]["familia_fora_pdm"] == "NOTEBOOK"
    etapas = await linhas(banco, "SELECT DISTINCT etapa FROM execucao_etapa WHERE pedido_id = 'N2'")
    assert {e["etapa"] for e in etapas} == {"classifica", "normaliza", "busca_similares"}


async def test_contador_conta_itens_distintos_e_propoe_classe_uma_vez(banco, settings):
    ctx, _ = await _ctx(banco, settings.model_copy(update={"fora_do_pdm_limiar_n": 2}), lambda pdm: _responder(pdm))
    for i, texto in enumerate(["notebook 16gb", "notebook 16gb", "notebook 32gb", "notebook 8gb"]):
        await inserir_pedido(banco, f"N{i}", texto)
        await processar_pendentes(ctx)
    itens = await linha(banco, "SELECT count(*) AS n FROM item_fora_pdm WHERE familia = 'NOTEBOOK'")
    propostas = await linhas(banco, "SELECT alvo, dados FROM proposta WHERE tipo = 'CLASSE_NOVA_PDM'")
    assert itens["n"] == 3
    assert len(propostas) == 1 and propostas[0]["alvo"] == "NOTEBOOK"


async def test_falta_informacao_gera_pergunta(banco, settings):
    texto = "parafuso sextavado m16 x 60 aco carbono zincado branco din 933"
    valores = {"ROSCA": ("METRICA GROSSA", "din 933"), "BITOLA": ("M16", "m16"), "COMPRIMENTO": ("60MM", "x 60"),
               "MATERIAL": ("ACO CARBONO", "aco carbono"), "ACABAMENTO": ("ZINCADO BRANCO", "zincado branco"),
               "NORMA": ("DIN 933", "din 933")}
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm, {texto: _resposta_extrai(pdm, "PDM001", valores)}))
    await inserir_pedido(banco, "F1", texto)
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT status, saida, id_pdm FROM pedido WHERE id = 'F1'")
    assert (p["status"], p["saida"], p["id_pdm"]) == ("AGUARDANDO_SOLICITANTE", "FALTA_INFORMACAO", "PDM001")
    d = await linha(banco, "SELECT pergunta FROM decisao WHERE pedido_id = 'F1'")
    assert "CLASSE RESISTENCIA" in d["pergunta"] and "8.8" in d["pergunta"]
    c = await linha(banco, "SELECT camada FROM classificacao WHERE chave = 'F1'")
    assert c["camada"] == "heuristica"


async def test_ja_existe_com_atributos_estruturados(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(
        pdm, {VALVULA_TEXTO: _resposta_extrai(pdm, "PDM040", _valvula_attrs(pdm))}))
    attrs = {k: v for k, (v, _t) in _valvula_attrs(ctx.pdm).items()}
    await inserir_material(banco, "10293847", VALVULA_BASE, "PDM040", attrs)
    await inserir_pedido(banco, "V1", VALVULA_TEXTO)
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT status, saida, codigo_material FROM pedido WHERE id = 'V1'")
    assert (p["status"], p["saida"], p["codigo_material"]) == ("CONCLUIDO", "JA_EXISTE", "10293847")
    d = await linha(banco, "SELECT especificacao, comparacoes, validacao FROM decisao WHERE pedido_id = 'V1'")
    assert d["especificacao"]["descricao_padrao"].startswith("VALVULA ESFERA; DIAMETRO NOMINAL: 2POL")
    assert d["especificacao"]["ncm"] == "8481.80.95"  # unique NCM of the class (PDM source)
    assert d["comparacoes"]["comparacoes"][0]["julgamento"] == "MESMO"


async def test_item_novo_sem_candidatos(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(
        pdm, {VALVULA_TEXTO: _resposta_extrai(pdm, "PDM040", _valvula_attrs(pdm))}))
    await inserir_pedido(banco, "V2", VALVULA_TEXTO)
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT status, fila, saida FROM pedido WHERE id = 'V2'")
    assert (p["status"], p["fila"], p["saida"]) == ("NA_FILA_CADASTRISTA", "ITEM_NOVO", "ITEM_NOVO")


async def test_candidato_legado_tem_atributos_extraidos_e_guardados(banco, settings):
    def responder(pdm):
        base = {k: (v, t) for k, (v, t) in _valvula_attrs(pdm).items()}
        return _responder(pdm, {
            VALVULA_TEXTO: _resposta_extrai(pdm, "PDM040", _valvula_attrs(pdm)),
            VALVULA_BASE: _resposta_extrai(pdm, "PDM040", base),
        })

    ctx, llm = await _ctx(banco, settings, responder)
    await inserir_material(banco, "10293847", VALVULA_BASE, "PDM040")  # legacy: no structured attributes
    await inserir_pedido(banco, "V3", VALVULA_TEXTO)
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT saida, codigo_material FROM pedido WHERE id = 'V3'")
    assert (p["saida"], p["codigo_material"]) == ("JA_EXISTE", "10293847")
    ev = await linha(banco, "SELECT fonte_tipo, metodo FROM evidencia WHERE chave = '10293847' LIMIT 1")
    assert (ev["fonte_tipo"], ev["metodo"]) == ("BASE", "copiado_da_base")
    assert sum(1 for e, _ in llm.chamadas if e == "extrai_json") == 2


class _BuscaFora:
    async def similares(self, req, traceparent=None):
        return RespostaBusca(busca_completa=False)

    async def exemplos(self, req, traceparent=None):
        return []


async def test_busca_indisponivel_nunca_vira_item_novo(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(
        pdm, {VALVULA_TEXTO: _resposta_extrai(pdm, "PDM040", _valvula_attrs(pdm))}), busca=_BuscaFora())
    await inserir_pedido(banco, "V4", VALVULA_TEXTO)
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT fila, saida FROM pedido WHERE id = 'V4'")
    assert (p["fila"], p["saida"]) == ("POSSIVEL_DUPLICATA", "POSSIVEL_DUPLICATA")


async def test_llm_fora_vai_para_falha_tecnica(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm, falha_classifica=True))
    await inserir_pedido(banco, "X1", "preciso de uma coisa qualquer")
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT status, fila FROM pedido WHERE id = 'X1'")
    assert (p["status"], p["fila"]) == ("NA_FILA_CADASTRISTA", "FALHA_TECNICA")
    e = await linha(banco, "SELECT status, erro_codigo FROM execucao_etapa WHERE pedido_id = 'X1'")
    assert (e["status"], e["erro_codigo"]) == ("FALHA", "SEM_CLASSIFICACAO")


async def test_extracao_invalida_vai_para_falha_tecnica(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm, {}))
    await inserir_pedido(banco, "X2", VALVULA_TEXTO)
    await processar_pendentes(ctx)
    assert (await linha(banco, "SELECT fila FROM pedido WHERE id = 'X2'"))["fila"] == "FALHA_TECNICA"


async def test_nao_sei_vai_para_cadastrista(banco, settings):
    ctx, llm = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    await inserir_pedido(banco, "S1", "parafuso sextavado m16")
    async with banco.connection() as conn:
        await conn.execute("INSERT INTO pedido_resposta (pedido_id, rodada, nao_sei, autor) VALUES ('S1', 1, true, 'rafael')")
    await processar_pendentes(ctx)
    p = await linha(banco, "SELECT status, fila FROM pedido WHERE id = 'S1'")
    assert (p["status"], p["fila"]) == ("NA_FILA_CADASTRISTA", "INFORMACAO_INSUFICIENTE")
    assert llm.chamadas == []


async def test_dois_workers_nao_pegam_o_mesmo_pedido(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    for i in range(4):
        await inserir_pedido(banco, f"Q{i}", "licença")
    ids = await asyncio.gather(*(reivindicar(ctx) for _ in range(4)))
    assert sorted(ids) == ["Q0", "Q1", "Q2", "Q3"]
    assert await reivindicar(ctx) is None


async def test_retomada_reaproveita_etapa_concluida(banco, settings):
    ctx, llm = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    await inserir_pedido(banco, "R1", "licença de software", status="EM_PROCESSAMENTO")
    async with banco.connection() as conn:
        await conn.execute("UPDATE pedido SET bloqueado_ate = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '-1 minute') WHERE id = 'R1'")
        await conn.execute(
            "INSERT INTO execucao_etapa (pedido_id, rodada, etapa, tentativa, status, saida) VALUES "
            "('R1', 1, 'classifica', 1, 'OK', ?)",
            ('{"resultado": "SERVICO", "camada": "llm", "regra": "anterior", "candidatos": [], '
             '"substantivo": null, "familia_fora_pdm": null, "modelo": "m"}',),
        )
    assert await processar_pendentes(ctx) == 1
    assert (await linha(banco, "SELECT status FROM pedido WHERE id = 'R1'"))["status"] == "DEVOLVIDO"
    assert llm.chamadas == []  # CLASSIFICA reused from the interrupted run


async def test_pedido_bloqueado_por_outro_worker_nao_e_pego(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    await inserir_pedido(banco, "L1", "licença", status="EM_PROCESSAMENTO")
    async with banco.connection() as conn:
        await conn.execute("UPDATE pedido SET bloqueado_ate = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '+1 minute') WHERE id = 'L1'")
    assert await reivindicar(ctx) is None


async def test_processar_pedido_inexistente(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    assert await processar_pedido(ctx, "NAO-EXISTE") == "INEXISTENTE"
