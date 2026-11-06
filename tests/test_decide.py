"""DECIDE: precision over coverage (plan section 9, Decide table)."""

import pytest

from cadastro.etapas.decide import Candidato, ValorCandidato, decidir
from cadastro.etapas.pergunta import gerar_pergunta
from fabricas import PARAFUSO_COMPLETO, attr, pdm_amostra, spec

PDM = pdm_amostra()

VALVULA = {
    "DIAMETRO NOMINAL": "2POL",
    "CLASSE PRESSAO": "800#",
    "MATERIAL CORPO": "ACO INOX FORJADO A182 F316",
    "CONEXAO": "ROSCA NPT",
    "PASSAGEM": "PLENA",
    "VEDACAO SEDE": "PTFE",
    "ACIONAMENTO": "ALAVANCA",
}


def _cand(chave, atributos, id_pdm="PDM001", estado="confirmado", **kw):
    return Candidato(
        chave=chave,
        id_pdm=id_pdm,
        atributos={k: ValorCandidato(v, estado) for k, v in atributos.items() if v},
        **kw,
    )


def test_candidato_com_valor_proposto_nao_confirma():
    d = _decidir("PDM040", VALVULA, [_cand("1", VALVULA, "PDM040", estado="proposto_aguardando_validacao")])
    assert d.saida == "POSSIVEL_DUPLICATA"


def _decidir(id_pdm, pedido, candidatos, busca_completa=True, **kw):
    return decidir(spec(id_pdm, pedido, **kw), PDM.classe(id_pdm), candidatos, busca_completa)


def test_valvula_igual_ja_existe():
    d = _decidir("PDM040", VALVULA, [_cand("10293847", VALVULA, "PDM040")])
    assert d.saida == "JA_EXISTE" and d.codigo == "10293847"


def test_m12_sem_classe_nao_faz_ponte():
    pedido = {**PARAFUSO_COMPLETO, "CLASSE RESISTENCIA": "8.8"}
    sem_classe = _cand("17730415", {**PARAFUSO_COMPLETO, "CLASSE RESISTENCIA": None})
    classe_109 = _cand("C", {**PARAFUSO_COMPLETO, "CLASSE RESISTENCIA": "10.9"})
    d = _decidir("PDM001", pedido, [sem_classe, classe_109])
    assert d.saida == "POSSIVEL_DUPLICATA"
    julg = {c.chave: c.julgamento for c in d.comparacoes}
    assert julg == {"17730415": "INSUFICIENTE", "C": "DIFERENTE"}


def test_m12_completo_reutiliza_e_ignora_incompleto():
    pedido = {**PARAFUSO_COMPLETO, "CLASSE RESISTENCIA": "8.8"}
    d = _decidir("PDM001", pedido, [_cand("A", pedido), _cand("B", {**pedido, "CLASSE RESISTENCIA": None})])
    assert d.saida == "JA_EXISTE" and d.codigo == "A"


def test_pedido_sem_classe_falta_informacao_com_pergunta():
    pedido = {k: v for k, v in PARAFUSO_COMPLETO.items() if k != "CLASSE RESISTENCIA"}
    s = spec("PDM001", pedido)
    d = decidir(s, PDM.classe("PDM001"), [], True)
    assert d.saida == "FALTA_INFORMACAO" and d.faltantes == ["CLASSE RESISTENCIA"]
    pergunta = gerar_pergunta(s, PDM.classe("PDM001"), d.faltantes)
    assert "CLASSE RESISTENCIA" in pergunta and "8.8" in pergunta and "não sei" in pergunta


def _rolamento(ref):
    return {"REFERENCIA": ref, "VEDACAO": "BORRACHA AMBOS LADOS", "FOLGA": "NORMAL"}


def test_sufixo_separa_rolamentos():
    d = _decidir("PDM020", _rolamento("6206-2RSH"), [_cand("X", _rolamento("6206-2Z"), "PDM020")])
    assert d.saida == "ITEM_NOVO"
    assert d.comparacoes[0].julgamento == "DIFERENTE"


def test_coincidencia_com_valor_proposto_nao_e_ja_existe():
    pedido = [attr(k, v) for k, v in VALVULA.items() if k != "MATERIAL CORPO"]
    pedido.append(attr("MATERIAL CORPO", VALVULA["MATERIAL CORPO"], estado="proposto_aguardando_validacao",
                       enriquecido=True))
    d = decidir(spec("PDM040", pedido), PDM.classe("PDM040"), [_cand("1", VALVULA, "PDM040")], True)
    assert d.saida == "POSSIVEL_DUPLICATA"
    assert "proposto" in d.comparacoes[0].motivo


def test_dois_candidatos_iguais_possivel_duplicata():
    d = _decidir("PDM040", VALVULA, [_cand("1", VALVULA, "PDM040"), _cand("2", VALVULA, "PDM040")])
    assert d.saida == "POSSIVEL_DUPLICATA" and "duplicidade" in d.motivo


@pytest.mark.parametrize(
    "busca_completa, saida",
    [(True, "ITEM_NOVO"), (False, "POSSIVEL_DUPLICATA")],
    ids=["busca-completa", "busca-incompleta"],
)
def test_sem_candidatos(busca_completa, saida):
    d = _decidir("PDM040", VALVULA, [], busca_completa)
    assert d.saida == saida
    assert bool(d.avisos) is not busca_completa


def test_filtros_de_marcas_diferentes_nao_sao_o_mesmo():
    pedido = {"FABRICANTE": "FLEETGUARD", "REFERENCIA FABRICANTE": "LF691A"}
    outro = _cand("9", {"FABRICANTE": "DONALDSON", "REFERENCIA FABRICANTE": "P550425"}, "PDM100")
    d = _decidir("PDM100", pedido, [outro], substantivo="FILTRO OLEO LUBRIFICANTE")
    assert d.saida != "JA_EXISTE"
    assert d.comparacoes[0].julgamento == "DIFERENTE"


def test_filtro_por_referencia_igual_ja_existe():
    pedido = {"FABRICANTE": "FLEETGUARD", "REFERENCIA FABRICANTE": "LF691A"}
    cand = Candidato(chave="23476944", id_pdm="PDM100", fabricante="FLEETGUARD", referencia_fabricante="LF691A")
    assert _decidir("PDM100", pedido, [cand], substantivo="FILTRO OLEO LUBRIFICANTE").saida == "JA_EXISTE"


def test_fora_do_pdm():
    assert decidir(spec(None, {}), None, [], True).saida == "FORA_DO_PDM"


@pytest.mark.parametrize(
    "candidato",
    [
        Candidato(chave="P1", tipo_registro="PEDIDO", id_pdm="PDM040"),
        Candidato(chave="B1", id_pdm="PDM040", status="BLOQUEADO"),
    ],
    ids=["pedido-aberto", "material-bloqueado"],
)
def test_so_materiais_ativos_contam(candidato):
    candidato.atributos = {k: ValorCandidato(v, "confirmado") for k, v in VALVULA.items()}
    assert _decidir("PDM040", VALVULA, [candidato]).saida == "ITEM_NOVO"


def test_classe_diferente_separa():
    d = _decidir("PDM040", VALVULA, [_cand("1", VALVULA, "PDM041")])
    assert d.saida == "ITEM_NOVO" and d.comparacoes[0].julgamento == "DIFERENTE"
