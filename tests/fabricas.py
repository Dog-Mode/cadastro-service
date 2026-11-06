"""Builders shared by the unit tests."""

import json
from functools import lru_cache
from pathlib import Path

from cadastro.dominio.especificacao import AtributoEspec, Especificacao, Evidencia, Fonte, Valor
from cadastro.pdm.modelo import Pdm

_FIXTURE = Path(__file__).parent / "fixtures" / "pdm_amostra.json"


@lru_cache(maxsize=1)
def pdm_amostra() -> Pdm:
    """Subset of the challenge PDM (14 classes) copied from the spreadsheet."""
    d = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    return Pdm.de_linhas(d["classes"], d["atributos"], d["ncm"], d["unidades"], d["substantivos"])


def evidencia_pedido(valor: str, aprovador: str | None = None) -> Evidencia:
    return Evidencia(
        fonte=Fonte(tipo="PEDIDO", documento="pedido SC-TESTE"),
        metodo="informado_pelo_solicitante",
        valor_original=valor,
        aprovador=aprovador,
    )


def attr(nome: str, valor: str | None, estado: str = "confirmado", **kw) -> AtributoEspec:
    evid = kw.pop("evidencias", None)
    if evid is None:
        evid = [evidencia_pedido(valor)] if valor and estado == "confirmado" else []
    return AtributoEspec(
        atributo=nome,
        valor_original=valor,
        valor_normalizado=valor,
        estado=estado if valor or estado != "confirmado" else "nao_informado",
        obrigatorio=kw.pop("obrigatorio", True),
        modo=kw.pop("modo", "informado_pelo_solicitante" if valor else None),
        evidencias=evid,
        **kw,
    )


def spec(id_pdm: str | None, atributos: dict[str, str | None] | list[AtributoEspec] = (), **kw) -> Especificacao:
    lista = (
        [attr(n, v) for n, v in atributos.items()] if isinstance(atributos, dict) else list(atributos)
    )
    base = dict(
        pedido_id="SC-TESTE",
        caminho="NORMAL" if id_pdm else "FORA_DO_PDM",
        id_pdm=id_pdm,
        texto_original="texto",
        texto_normalizado="TEXTO",
        atributos=lista,
    )
    for chave in ("fabricante", "referencia_fabricante"):
        if isinstance(kw.get(chave), str):
            kw[chave] = Valor(original=kw[chave], normalizado=kw[chave])
    base.update(kw)
    return Especificacao(**base)


PARAFUSO_COMPLETO = {
    "ROSCA": "METRICA GROSSA",
    "BITOLA": "M12",
    "COMPRIMENTO": "50MM",
    "CLASSE RESISTENCIA": "8.8",
    "MATERIAL": "ACO CARBONO",
    "ACABAMENTO": "ZINCADO BRANCO",
    "NORMA": "DIN 933",
}
