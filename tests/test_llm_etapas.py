"""CLASSIFICA (two layers), EXTRAI JSON guardrails and the question, with the fake LLM client."""

import os

import pytest

from cadastro.etapas.classifica import classificar
from cadastro.etapas.extrai import extrair, schema_classe, slug
from cadastro.etapas.pergunta import gerar_pergunta, reescrever
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.normaliza.classe import HeuristicaClasse
from fabricas import pdm_amostra

PDM = pdm_amostra()
HEUR = HeuristicaClasse(PDM)


def _llm_classifica(resposta):
    return ClienteLLMFalso(lambda etapa, msg, schema: resposta)


async def test_heuristica_decide_e_llm_nao_e_chamado():
    llm = _llm_classifica({"resultado": "PDM003"})
    r = await classificar("PARAF. SEXT M12X50 8.8", None, None, PDM, HEUR, llm, "m")
    assert (r.resultado, r.camada) == ("PDM001", "heuristica")
    assert llm.chamadas == []


async def test_heuristica_usa_produto_do_anexo():
    llm = _llm_classifica(None)
    r = await classificar("Segue ficha técnica em anexo.", "Retentor", None, PDM, HEUR, llm, "m")
    assert (r.resultado, r.camada) == ("PDM032", "heuristica") and llm.chamadas == []


async def test_sobressalente_pela_heuristica_traz_substantivo():
    r = await classificar("BUCHA EXCENTRICO BRITADOR CONICO", None, None, PDM, HEUR, _llm_classifica(None), "m")
    assert (r.resultado, r.substantivo) == ("PDM110", "BUCHA EXCENTRICO")


@pytest.mark.parametrize(
    "resposta, resultado, familia",
    [
        ({"resultado": "SERVICO", "substantivo": None, "familia_fora_pdm": None, "justificativa": "licenca"}, "SERVICO", None),
        ({"resultado": "FORA_DO_PDM", "substantivo": None, "familia_fora_pdm": "notebook", "justificativa": "x"}, "FORA_DO_PDM", "NOTEBOOK"),
        ({"resultado": "PDM110", "substantivo": "BUCHA EXCENTRICO", "familia_fora_pdm": None, "justificativa": "x"}, "PDM110", None),
    ],
    ids=["servico", "fora-do-pdm", "sobressalente-pelo-llm"],
)
async def test_llm_decide_quando_heuristica_nao_decide(resposta, resultado, familia):
    llm = _llm_classifica(resposta)
    r = await classificar("favor cadastrar licença de software", None, None, PDM, HEUR, llm, "modelo-x")
    assert (r.resultado, r.camada, r.familia_fora_pdm, r.modelo) == (resultado, "llm", familia, "modelo-x")
    assert len(llm.chamadas) == 1 and "<pedido>" in llm.chamadas[0][1]


@pytest.mark.parametrize(
    "resposta",
    [None, {"resultado": "PDM999"}],
    ids=["llm-falhou", "classe-inventada"],
)
async def test_llm_sem_resposta_valida_nao_forca_classe(resposta):
    r = await classificar("preciso de um negocio", None, None, PDM, HEUR, _llm_classifica(resposta), "m")
    assert r.resultado is None


async def test_substantivo_fora_da_lista_e_descartado():
    resposta = {"resultado": "PDM110", "substantivo": "INVENTADO", "familia_fora_pdm": None, "justificativa": "x"}
    r = await classificar("pedido livre", None, None, PDM, HEUR, _llm_classifica(resposta), "m")
    assert r.resultado == "PDM110" and r.substantivo is None


def test_schema_extracao_tem_enum_de_valores_permitidos():
    schema = schema_classe(PDM.classe("PDM001"))
    classe_res = schema["properties"]["atributos"]["properties"]["CLASSE_RESISTENCIA"]["properties"]["valor"]
    assert classe_res["enum"] == [*PDM.classe("PDM001").atributo("CLASSE RESISTENCIA").valores_permitidos, ""]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["atributos"]["properties"]["COMPRIMENTO"]["properties"]["valor"] == {"type": "string"}


def _unioes(no) -> int:
    if isinstance(no, dict):
        proprio = int("anyOf" in no or isinstance(no.get("type"), list))
        return proprio + sum(_unioes(v) for v in no.values())
    if isinstance(no, list):
        return sum(_unioes(v) for v in no)
    return 0


@pytest.mark.parametrize("id_pdm", sorted(PDM.classes))
def test_schema_sem_tipos_uniao(id_pdm):
    # The API limits structured-output schemas to 16 union-typed parameters; we use none.
    assert _unioes(schema_classe(PDM.classe(id_pdm))) == 0


async def test_string_vazia_vale_como_sem_valor():
    resposta = _resposta_parafuso(CLASSE_RESISTENCIA={"valor": "", "trecho_origem": "", "modo": "nenhum"})
    resposta.update({"fabricante": "", "quantidade": ""})
    spec, _ = await extrair("SC-X", _TEXTO, None, PDM.classe("PDM001"), None, [], ClienteLLMFalso(lambda e, m, s: resposta), "m")
    assert spec.atributo("CLASSE RESISTENCIA").estado == "nao_informado"
    assert spec.fabricante is None and spec.fora_da_identidade["quantidade"] is None


_TEXTO = "preciso de 10 parafuso sextavado m16 x 60 galvanizado 8.8 din 933 pra peneira"


def _resposta_parafuso(**sobrescrever):
    def item(valor, trecho, modo="informado_pelo_solicitante"):
        return {"valor": valor, "trecho_origem": trecho, "modo": modo if valor else "nenhum"}

    atributos = {
        "ROSCA": item("METRICA GROSSA", "din 933", "inferido_de_norma"),
        "BITOLA": item("M16", "m16"),
        "COMPRIMENTO": item("60MM", "x 60"),
        "CLASSE_RESISTENCIA": item("8.8", "8.8"),
        "MATERIAL": item(None, None),
        "ACABAMENTO": item(None, None),
        "NORMA": item("DIN 933", "din 933"),
    }
    atributos.update(sobrescrever)
    return {"atributos": atributos, "fabricante": None, "referencia_fabricante": None,
            "quantidade": "10", "aplicacao": "peneira"}


async def test_extrai_exemplo_ponta_a_ponta_do_briefing():
    llm = ClienteLLMFalso(lambda e, m, s: _resposta_parafuso())
    spec, avisos = await extrair("SC-X", _TEXTO, None, PDM.classe("PDM001"), None, [], llm, "m")
    assert spec.valor("BITOLA") == "M16" and spec.valor("CLASSE RESISTENCIA") == "8.8"
    rosca = spec.atributo("ROSCA")
    assert rosca.modo == "inferido_de_norma" and rosca.evidencias[0].fonte.tipo == "NORMA"
    assert spec.atributo("BITOLA").evidencias[0].fonte.tipo == "PEDIDO"
    assert spec.atributo("ACABAMENTO").estado == "nao_informado"  # "galvanizado" is ambiguous
    assert spec.fora_da_identidade == {"quantidade": "10", "aplicacao": "peneira"}
    assert spec.texto_original == _TEXTO and avisos == []


@pytest.mark.parametrize(
    "atributo, item, aviso",
    [
        ("CLASSE_RESISTENCIA", {"valor": "10.9", "trecho_origem": "10.9", "modo": "informado_pelo_solicitante"},
         "TRECHO_NAO_ENCONTRADO"),
        ("CLASSE_RESISTENCIA", {"valor": "12.9", "trecho_origem": "8.8", "modo": "informado_pelo_solicitante"},
         "VALOR_FORA_DA_LISTA"),
    ],
    ids=["valor-que-o-solicitante-nao-escreveu", "valor-fora-da-lista"],
)
async def test_guardrails_descartam_valor(atributo, item, aviso):
    llm = ClienteLLMFalso(lambda e, m, s: _resposta_parafuso(**{atributo: item}))
    spec, avisos = await extrair("SC-X", _TEXTO, None, PDM.classe("PDM001"), None, [], llm, "m")
    assert spec.atributo("CLASSE RESISTENCIA").estado == "nao_informado"
    assert any(aviso in a for a in avisos)


async def test_valor_do_anexo_vira_extraido_com_fonte_anexo():
    resposta = {"atributos": {slug(a.atributo): {"valor": None, "trecho_origem": None, "modo": "nenhum"}
                              for a in PDM.classe("PDM032").atributos},
                "fabricante": None, "referencia_fabricante": None, "quantidade": None, "aplicacao": None}
    resposta["atributos"]["DIAMETRO_EIXO"] = {"valor": "60MM", "trecho_origem": "Diametro eixo: 60 mm", "modo": "extraido"}
    llm = ClienteLLMFalso(lambda e, m, s: resposta)
    spec, _ = await extrair("SC-2", "Segue ficha técnica em anexo.", "Produto: Retentor\nDiametro eixo: 60 mm",
                            PDM.classe("PDM032"), None, [], llm, "m")
    a = spec.atributo("DIAMETRO EIXO")
    assert (a.modo, a.evidencias[0].fonte.tipo) == ("extraido", "ANEXO")


async def test_extrai_repete_uma_vez_e_desiste():
    llm = ClienteLLMFalso(lambda e, m, s: {"sem": "atributos"})
    assert await extrair("SC-X", _TEXTO, None, PDM.classe("PDM001"), None, [], llm, "m") is None
    assert len(llm.chamadas) == 2


async def test_exemplos_entram_no_prompt():
    llm = ClienteLLMFalso(lambda e, m, s: _resposta_parafuso())
    from cadastro.portas.modelos import Exemplo
    await extrair("SC-X", _TEXTO, None, PDM.classe("PDM001"), None,
                  [Exemplo(codigo="1", descricao_padrao="PARAFUSO SEXTAVADO; BITOLA: M12")], llm, "m")
    assert "PARAFUSO SEXTAVADO; BITOLA: M12" in llm.chamadas[0][1]


@pytest.mark.parametrize(
    "modelo, resposta_llm, usa_template",
    [
        ("", "qualquer", True),
        ("m", "Oi! Qual a CLASSE RESISTENCIA? Opções: 8.8, 10.9", False),
        ("m", "Oi! Qual a classe?", True),
        ("m", None, True),
    ],
    ids=["sem-modelo", "reescrita-valida", "reescrita-perdeu-atributo", "llm-falhou"],
)
async def test_reescrever_pergunta(modelo, resposta_llm, usa_template):
    template = gerar_pergunta(_spec_vazia(), PDM.classe("PDM001"), ["CLASSE RESISTENCIA"])
    texto = await reescrever(ClienteLLMFalso(lambda e, m, s: resposta_llm), modelo, template, ["CLASSE RESISTENCIA"])
    assert (texto == template) is usa_template


def _spec_vazia():
    from fabricas import spec
    return spec("PDM001", {})


# ── Real model (marked; skipped without the key; at most 3 calls) ───────────

@pytest.mark.llm_real
@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY não definida")
async def test_llm_real_classifica_servico_e_fora_do_pdm():
    from cadastro.llm.cliente import ClienteAnthropic

    modelo = os.environ.get("CADASTRO_LLM_MODEL_CLASSIFICA", "claude-sonnet-5-5")
    llm = ClienteAnthropic(os.environ["ANTHROPIC_API_KEY"], 120.0, limite_chamadas=3)
    servico = await classificar("licença de software de cad por 12 meses", None, None, PDM, HEUR, llm, modelo)
    notebook = await classificar("notebook 16gb ram para o técnico de automação", None, None, PDM, HEUR, llm, modelo)
    assert servico.resultado == "SERVICO"
    assert notebook.resultado == "FORA_DO_PDM" and notebook.familia_fora_pdm == "NOTEBOOK"
    assert llm.chamadas <= 3
