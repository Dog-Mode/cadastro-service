"""Outbox events (contract 4d): the full state after a change, never a diff."""

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

TIPOS_EVENTO = frozenset(
    {"material.criado", "material.atualizado", "material.bloqueado", "pedido.aberto", "pedido.encerrado"}
)


def dados_material(material: dict[str, Any], atributos: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the ``dados`` payload of a material event.

    Args:
        material: Row of ``material``.
        atributos: Rows of ``material_atributo`` for that code.

    Returns:
        JSON-serializable payload.
    """
    return {
        "id_pdm": material.get("id_pdm"),
        "status": material["status"],
        "codigo_ativo": material.get("codigo_ativo"),
        "descricao_padrao": material.get("descricao_longa"),
        "texto_normalizado": material.get("texto_busca") or material.get("descricao_longa") or "",
        "fabricante": material.get("fabricante"),
        "referencia_fabricante": material.get("referencia_fabricante"),
        "atributos": [
            {"atributo": a["atributo"], "valor_normalizado": a.get("valor_normalizado"), "estado": a["estado"]}
            for a in atributos
        ],
    }


SQL_INSERIR_EVENTO = (
    "INSERT INTO outbox_evento (tipo, chave, versao, dados) VALUES (%s, %s, %s, %s::jsonb)"
)


def parametros_evento(tipo: str, chave: str, versao: int, dados: dict[str, Any]) -> tuple:
    """Parameters for :data:`SQL_INSERIR_EVENTO`, validating the event type.

    Args:
        tipo: Event type from contract 4d.
        chave: Material code or request id.
        versao: Version of the entity after the change.
        dados: Full state payload.

    Returns:
        Tuple of SQL parameters.

    Raises:
        ValueError: Unknown event type.
    """
    if tipo not in TIPOS_EVENTO:
        raise ValueError(f"unknown event type {tipo}")
    return (tipo, chave, versao, json.dumps(dados, ensure_ascii=False))
