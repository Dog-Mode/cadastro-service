"""Small helpers shared by the use cases."""

import json
from typing import Any

from cadastro.store.snapshot import Connection as AsyncConnection

from cadastro.api.erros import ErroApi
from cadastro.store.eventos import SQL_INSERIR_EVENTO, parametros_evento


async def um(conn: AsyncConnection, sql: str, params: tuple = ()) -> dict | None:
    """First row of a query."""
    return await (await conn.execute(sql, params)).fetchone()


async def todos(conn: AsyncConnection, sql: str, params: tuple = ()) -> list[dict]:
    """All rows of a query."""
    return await (await conn.execute(sql, params)).fetchall()


def jsonb(valor: Any) -> str:
    """Serialize structured evidence for a JSON column."""
    return json.dumps(valor, ensure_ascii=False, default=str)


async def evento(conn: AsyncConnection, tipo: str, chave: str, versao: int, dados: dict) -> None:
    """Write an outbox event in the caller's transaction."""
    await conn.execute(SQL_INSERIR_EVENTO, parametros_evento(tipo, chave, versao, dados))


def nao_encontrado(recurso: str) -> ErroApi:
    """404 with a generic message."""
    return ErroApi(404, "NAO_ENCONTRADO", f"{recurso} não encontrado")


def conflito(codigo: str, mensagem: str) -> ErroApi:
    """409 for a state or version conflict."""
    return ErroApi(409, codigo, mensagem)
