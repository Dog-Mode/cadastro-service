"""When a PDM attribute applies (column ``QUANDO_SE_APLICA``, plan D12).

- ``sempre`` → applies; ``OBRIGATORIO`` decides.
- ``quando informado pelo fabricante`` → optional, never blocks.
- The 15 conditional rows → the hand-written table below, one entry per (class, attribute), each
  depending only on the noun or on a type attribute of the same item.
- Any other text → does not block and yields an ``APLICABILIDADE_DESCONHECIDA`` warning.
"""

import logging
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from cadastro.dominio.especificacao import Especificacao
from cadastro.pdm.modelo import AtributoPdm, ClassePdm

logger = logging.getLogger(__name__)

SEMPRE = "sempre"
QUANDO_FABRICANTE = "quando informado pelo fabricante"

# A condition returns True/False, or None when it cannot be evaluated yet (the attribute it depends
# on has no value; that attribute is mandatory itself, so its absence is reported on its own).
Condicao = Callable[[Especificacao], bool | None]


def _chave(texto: str | None) -> str:
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(c)
    )
    return " ".join(sem_acento.lower().split())


def _substantivo(spec: Especificacao) -> str | None:
    return (spec.substantivo or "").upper() or None


def _sub_em(*nomes: str) -> Condicao:
    def _f(spec: Especificacao) -> bool | None:
        s = _substantivo(spec)
        return None if s is None else s in nomes
    return _f


def _sub_comeca(prefixo: str, negar: bool = False) -> Condicao:
    def _f(spec: Especificacao) -> bool | None:
        s = _substantivo(spec)
        if s is None:
            return None
        return s.startswith(prefixo) != negar
    return _f


def _attr_em(atributo: str, *valores: str, negar: bool = False) -> Condicao:
    def _f(spec: Especificacao) -> bool | None:
        v = spec.valor(atributo)
        return None if v is None else (v in valores) != negar
    return _f


def _attr_contem(atributo: str, *trechos: str) -> Condicao:
    def _f(spec: Especificacao) -> bool | None:
        v = spec.valor(atributo)
        return None if v is None else any(t in v for t in trechos)
    return _f


def _attr_igual_numero(atributo: str, numero: int) -> Condicao:
    def _f(spec: Especificacao) -> bool | None:
        v = spec.valor(atributo)
        if v is None:
            return None
        digitos = "".join(ch for ch in v if ch.isdigit())
        return digitos == str(numero)
    return _f


@dataclass(frozen=True)
class RegraAplicabilidade:
    """Hand-written translation of one conditional ``QUANDO_SE_APLICA`` row."""

    texto: str
    condicao: Condicao


# (id_pdm, atributo) → rule. The text must match the PDM row (accents and case ignored); if the PDM
# changes the text, the row is treated as unknown instead of silently applying an outdated rule.
REGRAS: dict[tuple[str, str], RegraAplicabilidade] = {
    ("PDM050", "TIPO"): RegraAplicabilidade("somente FLANGE", _sub_comeca("FLANGE")),
    ("PDM050", "FACE"): RegraAplicabilidade("somente FLANGE", _sub_comeca("FLANGE")),
    ("PDM050", "DIAMETRO REDUZIDO"): RegraAplicabilidade(
        "somente TE REDUCAO, LUVA REDUCAO e BUCHA REDUCAO",
        _sub_em("TE REDUCAO", "LUVA REDUCAO", "BUCHA REDUCAO"),
    ),
    ("PDM050", "CLASSE PRESSAO"): RegraAplicabilidade(
        "todas, exceto conexões para solda de topo (BW)",
        _attr_em("CONEXAO", "SOLDA TOPO BW", negar=True),
    ),
    ("PDM050", "SCHEDULE"): RegraAplicabilidade(
        "somente conexões para solda de topo (BW)", _attr_em("CONEXAO", "SOLDA TOPO BW")
    ),
    ("PDM050", "CONEXAO"): RegraAplicabilidade(
        "todas, exceto FLANGE", _sub_comeca("FLANGE", negar=True)
    ),
    ("PDM060", "COR"): RegraAplicabilidade(
        "somente cabos de 1 condutor", _attr_igual_numero("NUMERO CONDUTORES", 1)
    ),
    ("PDM061", "FURO"): RegraAplicabilidade(
        "somente terminais de OLHAL e FORQUILHA", _attr_contem("TIPO", "OLHAL", "FORQUILHA")
    ),
    ("PDM062", "CORRENTE NOMINAL"): RegraAplicabilidade(
        "somente MINIDISJUNTOR DIN e CAIXA MOLDADA",
        _attr_em("TIPO", "MINIDISJUNTOR DIN", "CAIXA MOLDADA"),
    ),
    ("PDM062", "CAPACIDADE INTERRUPCAO"): RegraAplicabilidade(
        "somente MINIDISJUNTOR DIN e CAIXA MOLDADA",
        _attr_em("TIPO", "MINIDISJUNTOR DIN", "CAIXA MOLDADA"),
    ),
    ("PDM062", "FAIXA AJUSTE"): RegraAplicabilidade(
        "somente disjuntor MOTOR", _attr_em("TIPO", "MOTOR")
    ),
    ("PDM062", "CURVA"): RegraAplicabilidade(
        "somente MINIDISJUNTOR DIN", _attr_em("TIPO", "MINIDISJUNTOR DIN")
    ),
    ("PDM070", "CANO"): RegraAplicabilidade(
        "somente VAQUETA e RASPA", _attr_contem("MATERIAL", "VAQUETA", "RASPA")
    ),
    ("PDM081", "ESPESSURA"): RegraAplicabilidade(
        "somente CORTE e DESBASTE", _attr_em("TIPO", "CORTE", "DESBASTE")
    ),
    ("PDM081", "GRAO"): RegraAplicabilidade("somente FLAP", _attr_em("TIPO", "FLAP")),
}


@dataclass(frozen=True)
class Aplicabilidade:
    """Outcome for one attribute."""

    atributo: AtributoPdm
    aplica: bool | None
    exigido: bool
    aviso: str | None = None


def avaliar(classe: ClassePdm, spec: Especificacao) -> list[Aplicabilidade]:
    """Decide, for each attribute of the class, whether it applies and is required.

    Args:
        classe: The PDM class.
        spec: The structured request (substantivo and type attributes drive the conditions).

    Returns:
        One entry per class attribute, in PDM order.
    """
    saida: list[Aplicabilidade] = []
    for a in classe.atributos:
        quando = _chave(a.quando_se_aplica)
        if quando in ("", SEMPRE):
            saida.append(Aplicabilidade(a, True, a.obrigatorio))
            continue
        if quando == QUANDO_FABRICANTE:
            saida.append(Aplicabilidade(a, None, False))
            continue
        regra = REGRAS.get((classe.id_pdm, a.atributo))
        if regra is None or _chave(regra.texto) != quando:
            logger.warning(
                "Unknown applicability for %s/%s: %s", classe.id_pdm, a.atributo, a.quando_se_aplica
            )
            saida.append(
                Aplicabilidade(a, None, False, aviso=f"APLICABILIDADE_DESCONHECIDA: {a.quando_se_aplica}")
            )
            continue
        aplica = regra.condicao(spec)
        saida.append(Aplicabilidade(a, aplica, bool(aplica) and a.obrigatorio))
    return saida


def atributos_decisivos(classe: ClassePdm, spec: Especificacao) -> list[str]:
    """Attributes that decide identity (PDM rule 10).

    Args:
        classe: The PDM class.
        spec: The structured request.

    Returns:
        For reference classes, manufacturer and part number; otherwise the mandatory attributes
        that apply to this item.
    """
    if classe.por_referencia:
        return ["FABRICANTE", "REFERENCIA FABRICANTE"]
    return [ap.atributo.atributo for ap in avaliar(classe, spec) if ap.exigido]
