"""Canonical normalization and class heuristic: the ETL spec cases now live here (plan D9, D18)."""

import pytest

from cadastro.etapas.normaliza import normalizar
from cadastro.normaliza.classe import OBSOLETE_MARKER, HeuristicaClasse, search_text
from cadastro.normaliza.texto import (
    RULE_NCM,
    normalize_ncm,
    normalize_reference,
    normalize_text,
    normalize_unit,
)
from fabricas import attr, pdm_amostra, spec

# Same ids as etl/scripts/verify_spec.py (pure cases).
_CASOS = [
    ("ncm-8-digits", lambda: normalize_ncm("73181500")[:2], ("7318.15.00", RULE_NCM)),
    ("ncm-partial-dots", lambda: normalize_ncm("7318.1500")[0], "7318.15.00"),
    ("ncm-standard-no-log", lambda: normalize_ncm("7318.15.00")[1], None),
    ("ncm-7-digits-invalid", lambda: normalize_ncm("7318150")[2], False),
    ("unit-pc-cedilla", lambda: normalize_unit("PÇ")[0], "PC"),
    ("unit-cx-kept", lambda: normalize_unit("CX")[0], "CX"),
    ("ref-suffix-kept", lambda: normalize_reference("6206-2RSH")[0], "6206-2RSH"),
    ("ref-slash-kept", lambda: normalize_reference(" 6205-2rs/c3 ")[0], "6205-2RS/C3"),
    ("text-decimal-kept", lambda: normalize_text("parafuso m10x1,25 1/2pol")[0], "PARAFUSO M10X1,25 1/2POL"),
    ("text-accent", lambda: normalize_text("válvula  esfera aço")[0], "VALVULA ESFERA ACO"),
    ("search-paraf", lambda: search_text("PARAF. SEXT M12X50 8.8").split()[:2], ["PARAFUSO", "SEXTAVADO"]),
    ("search-keeps-8.8", lambda: "8.8" in search_text("PARAF. SEXT M12X50 8.8").split(), True),
    ("search-pca-head-only", lambda: search_text("PCA SEXTAVADA M16 PCA").split()[-1], "PCA"),
    (
        "obsolete-marker",
        lambda: OBSOLETE_MARKER.match("NAO UTILIZAR - USAR COD 14134058 - CORREIA").group(1),
        "14134058",
    ),
    ("leading-zeros-kept", lambda: normalize_text("00123")[0], "00123"),
    ("letter-o-not-zero", lambda: normalize_reference("6O06")[0], "6O06"),
]


@pytest.mark.parametrize("fn, esperado", [(c[1], c[2]) for c in _CASOS], ids=[c[0] for c in _CASOS])
def test_normalizadores(fn, esperado):
    assert fn() == esperado


HEUR = HeuristicaClasse(pdm_amostra())


@pytest.mark.parametrize(
    "texto, grupo, classe",
    [
        ("PARAF. SEXT M12X50 8.8", None, "PDM001"),
        ("PARAFUSO SEXTAVADO INTERNO CILINDRICA M16X150 12.9", None, "PDM002"),
        ("ROL RIG ESFERAS 6205-2RSH/C3 SKF", None, "PDM020"),
        ("VALV ESF 2\" AISI 316 NPT", None, "PDM040"),
        ("BUCHA EXCENTRICO BRITADOR CONICO RAPTOR 450", None, "PDM110"),
        ("FLANGE CEGO 2POL 150#", None, "PDM050"),
        ("ROLETE CARGA CORREIA TC-04", None, "PDM110"),
    ],
    ids=["paraf-abreviado", "sextavado-interno", "rolamento", "valvula", "sobressalente", "conexao", "rolete-nao-e-rolamento"],
)
def test_heuristica_decide(texto, grupo, classe):
    assert HEUR.propose(texto, grupo).id_pdm == classe


@pytest.mark.parametrize(
    "texto, grupo, regra",
    [
        ("favor cadastrar bucha excentrico britador", None, "SUBSTANTIVO NAO RECONHECIDO"),
        ("LUVA PVC", "EPI01", "CLASSE AMBIGUA"),
        ("", None, "SEM DESCRICAO"),
        ("ROL 6205-2RSH/C3 SKF", None, "QUALIFICADOR NAO IDENTIFICADO"),
    ],
    ids=["texto-livre-de-pedido", "luva-ambigua-no-grupo-epi", "vazio", "rolamento-sem-qualificador"],
)
def test_heuristica_nao_decide(texto, grupo, regra):
    proposta = HEUR.propose(texto, grupo)
    assert proposta.id_pdm is None and proposta.rule.startswith(regra)


def test_normalizar_preserva_original_e_registra():
    s = spec(
        "PDM020",
        [attr("REFERENCIA", "6206-2rsh"), attr("VEDACAO", "borracha ambos lados")],
        texto_original="rolamento  6206-2rsh",
        referencia_fabricante=" 6206-2rsh ",
        unidade="PÇ",
        ncm="84821010",
    )
    n = normalizar(s)
    assert n.texto_original == "rolamento  6206-2rsh"
    assert n.texto_normalizado == "ROLAMENTO 6206-2RSH"
    assert n.atributo("REFERENCIA").valor_original == "6206-2rsh"
    assert n.atributo("REFERENCIA").valor_normalizado == "6206-2RSH"
    assert n.referencia_fabricante.normalizado == "6206-2RSH"
    assert (n.unidade, n.ncm) == ("PC", "8482.10.10")
    campos = {t.campo for t in n.transformacoes}
    assert {"texto", "REFERENCIA", "VEDACAO", "REFERENCIA FABRICANTE", "UNIDADE", "NCM"} <= campos
    assert all(t.regra for t in n.transformacoes)
    assert s.atributo("REFERENCIA").valor_normalizado == "6206-2rsh"  # input copy untouched
