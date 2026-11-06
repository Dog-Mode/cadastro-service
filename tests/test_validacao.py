"""Validation rules V-01 to V-17 and the QUANDO_SE_APLICA table (plan section 8)."""

import pytest

from cadastro.dominio.especificacao import Evidencia, Fonte
from cadastro.validacao import aplicabilidade
from cadastro.validacao.regras import (
    ContextoValidacao,
    descricao_padrao,
    v15_bloqueio,
    v16_proposta,
    validar,
)
from fabricas import PARAFUSO_COMPLETO, attr, pdm_amostra, spec

PDM = pdm_amostra()
CTX = ContextoValidacao(allowlist=frozenset({"skf.com"}))


def _parafuso(**kw):
    atributos = kw.pop("atributos", PARAFUSO_COMPLETO)
    s = spec("PDM001", atributos, unidade=kw.pop("unidade", "PC"), ncm=kw.pop("ncm", "7318.15.00"), **kw)
    if "descricao_padrao" not in kw:
        s.descricao_padrao = descricao_padrao(PDM.classe("PDM001"), s)
    return s


def _regras(resultado) -> set[str]:
    return {f.regra for f in resultado.falhas}


def test_parafuso_completo_passa():
    r = validar(_parafuso(), PDM, CTX)
    assert r.ok, r.como_dict()
    assert [f.regra for f in r.nao_verificadas] == ["V-08"]  # official NCM table not loaded


@pytest.mark.parametrize(
    "s, regra",
    [
        pytest.param(spec("PDM999", {}), "V-01", id="V-01-classe-inexistente"),
        pytest.param(spec(None, {}, caminho="NORMAL"), "V-01", id="V-01-classe-nula"),
        pytest.param(
            _parafuso(atributos={k: v for k, v in PARAFUSO_COMPLETO.items() if k != "CLASSE RESISTENCIA"}),
            "V-02",
            id="V-02-parafuso-sem-classe",
        ),
        pytest.param(_parafuso(atributos={**PARAFUSO_COMPLETO, "CLASSE RESISTENCIA": "8,8"}), "V-03", id="V-03-8-virgula-8"),
        pytest.param(_parafuso(atributos={**PARAFUSO_COMPLETO, "ACABAMENTO": "GALVANIZADO"}), "V-03", id="V-03-galvanizado"),
        pytest.param(_parafuso(atributos={**PARAFUSO_COMPLETO, "COMPRIMENTO": "50.5MM"}), "V-04", id="V-04-decimal-ponto"),
        pytest.param(_parafuso(unidade="CX"), "V-05", id="V-05-caixa"),
        pytest.param(_parafuso(ncm="73181500"), "V-06", id="V-06-sem-pontos"),
        pytest.param(_parafuso(ncm="7318.16.00"), "V-07", id="V-07-ncm-de-porca"),
        pytest.param(_parafuso(descricao_padrao="parafuso sextavado"), "V-11", id="V-11-minusculas"),
        pytest.param(
            _parafuso(descricao_padrao="PARAFUSO SEXTAVADO; BITOLA: M12; ROSCA: METRICA GROSSA"),
            "V-11",
            id="V-11-ordem-trocada",
        ),
    ],
)
def test_regra_reprova(s, regra):
    assert regra in _regras(validar(s, PDM, CTX))


@pytest.mark.parametrize(
    "valor, ok",
    [("16,25MM", True), ("16.25MM", False), ("50MM", True), ("50 MM", False)],
    ids=["mm-virgula", "mm-ponto", "mm-inteiro", "mm-espaco"],
)
def test_v04_milimetro(valor, ok):
    r = validar(_parafuso(atributos={**PARAFUSO_COMPLETO, "COMPRIMENTO": valor}), PDM, CTX)
    assert ("V-04" in _regras(r)) is not ok


@pytest.mark.parametrize(
    "valor, ok",
    [("1.1/4POL", True), ("1/2POL", True), ("2POL", True), ("1,25POL", False)],
    ids=["fracao-mista", "fracao", "inteiro", "decimal"],
)
def test_v04_polegada(valor, ok):
    s = spec(
        "PDM040",
        {"DIAMETRO NOMINAL": valor, "CLASSE PRESSAO": "800#", "MATERIAL CORPO": "ACO CARBONO FORJADO A105",
         "CONEXAO": "ROSCA NPT", "PASSAGEM": "PLENA", "VEDACAO SEDE": "PTFE", "ACIONAMENTO": "ALAVANCA"},
        unidade="PC", ncm="8481.80.95",
    )
    s.descricao_padrao = descricao_padrao(PDM.classe("PDM040"), s)
    assert ("V-04" in _regras(validar(s, PDM, CTX))) is not ok


def test_v05_luva_em_pares():
    s = spec("PDM070", {"MATERIAL": "RASPA", "TAMANHO": "G", "CA": "12345"}, unidade="PR", ncm="4203.29.00")
    s.descricao_padrao = descricao_padrao(PDM.classe("PDM070"), s)
    assert "V-05" not in _regras(validar(s, PDM, CTX))


def test_v07_porca_com_ncm_de_parafuso_sugere_o_certo():
    s = spec("PDM003", {}, unidade="PC", ncm="7318.15.00")
    falha = next(f for f in validar(s, PDM, CTX).falhas if f.regra == "V-07")
    assert "7318.16.00" in falha.motivo and "fiscal" in falha.motivo


@pytest.mark.parametrize(
    "aplicacao, substantivo, ncm, ok",
    [
        ("BRITADOR CONICO", "BUCHA EXCENTRICO", "8474.90.00", True),
        ("BRITADOR CONICO", "BUCHA EXCENTRICO", "8413.91.90", False),
        ("CAMINHAO FORA DE ESTRADA", "PASTILHA FREIO", "8708.30.11", True),
        ("CAMINHAO FORA DE ESTRADA", "PASTILHA FREIO", "8708.99.90", False),
    ],
    ids=["britador-ok", "britador-ncm-de-bomba", "excecao-pastilha-ok", "excecao-pastilha-ignorada"],
)
def test_v07_sobressalente(aplicacao, substantivo, ncm, ok):
    s = spec("PDM110", {"APLICACAO": aplicacao}, substantivo=substantivo, unidade="PC", ncm=ncm)
    assert ("V-07" in _regras(validar(s, PDM, CTX))) is not ok


@pytest.mark.parametrize(
    "vigente, falha, nao_verificada",
    [(True, False, False), (False, True, False), (None, False, True)],
    ids=["vigente", "inexistente", "tabela-vazia"],
)
def test_v08_ncm_oficial(vigente, falha, nao_verificada):
    ctx = ContextoValidacao(ncm_vigente=lambda _c: vigente, allowlist=CTX.allowlist)
    r = validar(_parafuso(), PDM, ctx)
    assert ("V-08" in _regras(r)) is falha
    assert any(f.regra == "V-08" for f in r.nao_verificadas) is nao_verificada


def _enriquecido(documento: str) -> list:
    a = attr("DIAMETRO INTERNO", "30MM", estado="proposto_aguardando_validacao", obrigatorio=False,
             enriquecido=True, evidencias=[])
    if documento is not None:
        a.evidencias = [Evidencia(fonte=Fonte(tipo="CATALOGO_FABRICANTE", documento=documento), metodo="extraido")]
    return [a]


def _rolamento(extra):
    base = [attr("REFERENCIA", "6206-2RSH"), attr("VEDACAO", "BORRACHA AMBOS LADOS"), attr("FOLGA", "NORMAL")]
    s = spec("PDM020", base + extra, unidade="PC", ncm="8482.10.10")
    s.descricao_padrao = descricao_padrao(PDM.classe("PDM020"), s)
    return s


@pytest.mark.parametrize(
    "documento, regras_esperadas",
    [
        ("https://www.skf.com/catalogo/6206-2RSH", set()),
        ("https://marketplace.example/6206", {"V-17"}),
        ("   ", {"V-09"}),
    ],
    ids=["fabricante-na-allowlist", "marketplace", "sem-fonte"],
)
def test_v09_v17_enriquecido(documento, regras_esperadas):
    r = validar(_rolamento(_enriquecido(documento)), PDM, CTX)
    assert _regras(r) == regras_esperadas


def test_v17_sem_allowlist_reprova_url():
    r = validar(_rolamento(_enriquecido("https://www.skf.com/x")), PDM, ContextoValidacao(allowlist=None))
    assert "V-17" in _regras(r)


def test_v10_confirmado_sem_evidencia():
    s = _parafuso()
    s.atributos[0].evidencias = []
    assert "V-10" in _regras(validar(s, PDM, CTX))


def test_v10_na_gravacao_exige_aprovador():
    assert "V-10" in _regras(validar(_parafuso(), PDM, ContextoValidacao(na_gravacao=True, allowlist=CTX.allowlist)))
    aprovado = _parafuso()
    for a in aprovado.atributos:
        for e in a.evidencias:
            e.aprovador = "camila"
    assert "V-10" not in _regras(validar(aprovado, PDM, ContextoValidacao(na_gravacao=True, allowlist=CTX.allowlist)))


def test_v12_filtro_sem_referencia():
    s = spec("PDM100", {"FABRICANTE": "FLEETGUARD"}, substantivo="FILTRO OLEO LUBRIFICANTE", unidade="PC",
             ncm="8421.23.00")
    falhas = [f for f in validar(s, PDM, CTX).falhas if f.regra == "V-12"]
    assert [f.atributo for f in falhas] == ["REFERENCIA FABRICANTE"]


@pytest.mark.parametrize(
    "descricao, unidade, ncm, regras",
    [
        ("NOTEBOOK 16GB RAM", "PC", "8471.30.12", set()),
        ("NOTEBOOK 16GB RAM", "PC", None, {"V-06"}),
        ("notebook", "PC", "8471.30.12", {"V-13"}),
        ("NOTEBOOK 16GB RAM", "CX", "8471.30.12", {"V-13"}),
    ],
    ids=["minimo-ok", "sem-ncm", "descricao-nao-normalizada", "unidade-fora"],
)
def test_v13_pdm_pendente(descricao, unidade, ncm, regras):
    s = spec(None, {}, pdm_pendente=True, descricao_padrao=descricao, unidade=unidade, ncm=ncm)
    assert _regras(validar(s, PDM, CTX)) == regras


def test_v14_identidade_ja_ativa():
    ctx = ContextoValidacao(identidade_ja_ativa=True, allowlist=CTX.allowlist)
    assert "V-14" in _regras(validar(_parafuso(), PDM, ctx))


@pytest.mark.parametrize(
    "ativo, esperado",
    [
        ({"codigo": "2", "status": "ATIVO", "id_pdm": "PDM040"}, []),
        (None, ["V-15"]),
        ({"codigo": "1", "status": "ATIVO", "id_pdm": "PDM040"}, ["V-15"]),
        ({"codigo": "2", "status": "BLOQUEADO", "id_pdm": "PDM040"}, ["V-15"]),
        ({"codigo": "2", "status": "ATIVO", "id_pdm": "PDM041"}, ["V-15"]),
    ],
    ids=["ok", "inexistente", "si-mesmo", "aponta-para-bloqueado", "outra-classe"],
)
def test_v15_bloqueio(ativo, esperado):
    assert [f.regra for f in v15_bloqueio("1", ativo, "PDM040")] == esperado


@pytest.mark.parametrize(
    "status, vp, va, vi, falha",
    [("APROVADA", 3, 3, 3, False), ("SUGERIDA", 3, 3, 3, True), ("APROVADA", 2, 3, 3, True), ("APROVADA", 3, 3, 2, True)],
    ids=["ok", "nao-aprovada", "material-mudou", "versao-informada-antiga"],
)
def test_v16_proposta(status, vp, va, vi, falha):
    assert bool(v16_proposta(status, vp, va, vi)) is falha


# ── QUANDO_SE_APLICA: one test per line of the hand-written table ────────────

_CASOS_APLICABILIDADE = [
    ("PDM050", "TIPO", dict(substantivo="FLANGE"), dict(substantivo="TE")),
    ("PDM050", "FACE", dict(substantivo="FLANGE"), dict(substantivo="NIPLE")),
    ("PDM050", "DIAMETRO REDUZIDO", dict(substantivo="TE REDUCAO"), dict(substantivo="TE")),
    ("PDM050", "CLASSE PRESSAO", dict(attrs={"CONEXAO": "ROSCA NPT"}), dict(attrs={"CONEXAO": "SOLDA TOPO BW"})),
    ("PDM050", "SCHEDULE", dict(attrs={"CONEXAO": "SOLDA TOPO BW"}), dict(attrs={"CONEXAO": "ROSCA NPT"})),
    ("PDM050", "CONEXAO", dict(substantivo="COTOVELO 90 GRAUS"), dict(substantivo="FLANGE")),
    ("PDM060", "COR", dict(attrs={"NUMERO CONDUTORES": "1"}), dict(attrs={"NUMERO CONDUTORES": "3"})),
    ("PDM061", "FURO", dict(attrs={"TIPO": "PRE-ISOLADO OLHAL"}), dict(attrs={"TIPO": "PRE-ISOLADO PINO"})),
    ("PDM062", "CORRENTE NOMINAL", dict(attrs={"TIPO": "CAIXA MOLDADA"}), dict(attrs={"TIPO": "MOTOR"})),
    ("PDM062", "CAPACIDADE INTERRUPCAO", dict(attrs={"TIPO": "MINIDISJUNTOR DIN"}), dict(attrs={"TIPO": "MOTOR"})),
    ("PDM062", "FAIXA AJUSTE", dict(attrs={"TIPO": "MOTOR"}), dict(attrs={"TIPO": "CAIXA MOLDADA"})),
    ("PDM062", "CURVA", dict(attrs={"TIPO": "MINIDISJUNTOR DIN"}), dict(attrs={"TIPO": "CAIXA MOLDADA"})),
    ("PDM070", "CANO", dict(attrs={"MATERIAL": "RASPA"}), dict(attrs={"MATERIAL": "NITRILICA"})),
    ("PDM081", "ESPESSURA", dict(attrs={"TIPO": "CORTE"}), dict(attrs={"TIPO": "FLAP"})),
    ("PDM081", "GRAO", dict(attrs={"TIPO": "FLAP"}), dict(attrs={"TIPO": "DESBASTE"})),
]


def _spec_aplic(id_pdm, caso):
    return spec(id_pdm, caso.get("attrs", {}), substantivo=caso.get("substantivo"))


@pytest.mark.parametrize(
    "id_pdm, atributo, aplica, nao_aplica",
    _CASOS_APLICABILIDADE,
    ids=[f"{c[0]}-{c[1]}" for c in _CASOS_APLICABILIDADE],
)
def test_aplicabilidade_por_linha(id_pdm, atributo, aplica, nao_aplica):
    classe = PDM.classe(id_pdm)

    def _resultado(caso):
        return next(a for a in aplicabilidade.avaliar(classe, _spec_aplic(id_pdm, caso)) if a.atributo.atributo == atributo)

    assert _resultado(aplica).aplica is True
    assert _resultado(nao_aplica).aplica is False
    assert _resultado(nao_aplica).exigido is False


def test_tabela_cobre_todas_as_linhas_condicionais_do_pdm():
    condicionais = {
        (c.id_pdm, a.atributo)
        for c in PDM.classes.values()
        for a in c.atributos
        if aplicabilidade._chave(a.quando_se_aplica) not in ("", aplicabilidade.SEMPRE, aplicabilidade.QUANDO_FABRICANTE)
    }
    assert condicionais == set(aplicabilidade.REGRAS)
    assert len(condicionais) == 15


def test_quando_informado_pelo_fabricante_nunca_bloqueia():
    s = spec("PDM100", {"FABRICANTE": "FLEETGUARD", "REFERENCIA FABRICANTE": "LF691A"},
             substantivo="FILTRO OLEO LUBRIFICANTE", unidade="PC", ncm="8421.23.00")
    assert not [f for f in validar(s, PDM, CTX).falhas if f.atributo in ("ALTURA", "DIAMETRO EXTERNO", "ROSCA")]


def test_aplicabilidade_desconhecida_gera_aviso_e_nao_bloqueia():
    classe = PDM.classe("PDM060")
    alterada = type(classe)(**{**classe.__dict__, "atributos": [
        type(a)(**{**a.__dict__, "quando_se_aplica": "somente cabos azuis"}) if a.atributo == "COR" else a
        for a in classe.atributos
    ]})
    cor = next(a for a in aplicabilidade.avaliar(alterada, spec("PDM060", {})) if a.atributo.atributo == "COR")
    assert cor.exigido is False and "APLICABILIDADE_DESCONHECIDA" in cor.aviso


def test_decisivos_classe_de_referencia():
    assert aplicabilidade.atributos_decisivos(PDM.classe("PDM100"), spec("PDM100", {})) == [
        "FABRICANTE", "REFERENCIA FABRICANTE"]
