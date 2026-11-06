"""NORMALIZA: safe normalization of the structured request (plan REQ-7).

The original value is always kept next to the normalized one, every change is logged with the rule
that justified it, and the normalized form is used only to search and compare.
"""

import logging

from cadastro.dominio.especificacao import Especificacao, Transformacao, Valor
from cadastro.normaliza.texto import (
    RULE_NCM,
    normalize_ncm,
    normalize_reference,
    normalize_text,
    normalize_unit,
)

logger = logging.getLogger(__name__)


def normalizar(spec: Especificacao) -> Especificacao:
    """Return a copy of the specification with normalized values and the transformation log.

    Args:
        spec: Structured request as extracted.

    Returns:
        A new specification; originals untouched.
    """
    novo = spec.model_copy(deep=True)
    log: list[Transformacao] = list(novo.transformacoes)

    def _registrar(campo: str, original: str | None, normalizado: str | None, regra: str | None) -> None:
        if regra and original is not None and normalizado is not None:
            log.append(Transformacao(campo=campo, original=original, normalizado=normalizado, regra=regra))

    texto, regra = normalize_text(novo.texto_original)
    novo.texto_normalizado = texto or ""
    _registrar("texto", novo.texto_original, texto, regra)

    for a in novo.atributos:
        origem = a.valor_original if a.valor_original is not None else a.valor_normalizado
        if origem is None:
            continue
        valor, regra = normalize_text(origem)
        a.valor_normalizado = valor
        _registrar(a.atributo, origem, valor, regra)

    if novo.fabricante and novo.fabricante.original is not None:
        valor, regra = normalize_text(novo.fabricante.original)
        novo.fabricante = Valor(original=novo.fabricante.original, normalizado=valor)
        _registrar("FABRICANTE", novo.fabricante.original, valor, regra)
    if novo.referencia_fabricante and novo.referencia_fabricante.original is not None:
        valor, regra = normalize_reference(novo.referencia_fabricante.original)
        novo.referencia_fabricante = Valor(original=novo.referencia_fabricante.original, normalizado=valor)
        _registrar("REFERENCIA FABRICANTE", novo.referencia_fabricante.original, valor, regra)
    if novo.unidade:
        valor, regra = normalize_unit(novo.unidade)
        _registrar("UNIDADE", novo.unidade, valor, regra)
        novo.unidade = valor
    if novo.ncm:
        valor, regra, valido = normalize_ncm(novo.ncm)
        if valido:
            _registrar("NCM", novo.ncm, valor, regra or (RULE_NCM if valor != novo.ncm else None))
            novo.ncm = valor
    novo.transformacoes = log
    return novo
