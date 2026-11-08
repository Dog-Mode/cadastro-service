"""Use cases of the saneamento trigger: create a batch, read its progress."""

import json

from cadastro.store.snapshot import SnapshotStore as AsyncConnectionPool

from cadastro.api.erros import ErroApi
from cadastro.api.seguranca import Identidade
from cadastro.orquestrador.saneamento import LIMITE_LOTE
from cadastro.servicos.comum import nao_encontrado, um


async def criar_lote(pool: AsyncConnectionPool, id_pdm: str | None, codigos: list[str] | None, limite: int,
                     quem: Identidade) -> dict:
    """Queue a batch by PDM class or by codes; the worker generates proposals, never writes materials."""
    if bool(id_pdm) == bool(codigos):
        raise ErroApi(422, "ENTRADA_INVALIDA", "Informe id_pdm ou codigos (um dos dois)")
    if not 1 <= limite <= LIMITE_LOTE:
        raise ErroApi(422, "LOTE_GRANDE_DEMAIS", f"O lote vai de 1 a {LIMITE_LOTE} materiais")
    escopo = {"id_pdm": id_pdm, "codigos": codigos, "limite": limite}
    async with pool.connection() as conn, conn.transaction():
        if codigos:
            total = (await um(conn, "SELECT count(*) AS n FROM material WHERE codigo IN (SELECT value FROM json_each(?)) AND status = 'ATIVO'", (codigos,)))["n"]
        else:
            total = (await um(conn, "SELECT count(*) AS n FROM material WHERE id_pdm = ? AND status = 'ATIVO'", (id_pdm,)))["n"]
        if total == 0:
            raise ErroApi(422, "LOTE_VAZIO", "Nenhum material ATIVO no escopo")
        linha = await um(conn, "INSERT INTO lote_saneamento (escopo, status, total, solicitante) VALUES (?, 'PENDENTE', ?, ?) "
                               "RETURNING id", (json.dumps(escopo), min(total, limite), quem.usuario_id))
    return {"lote_id": linha["id"], "status": "PENDENTE", "total": min(total, limite)}


async def obter_lote(pool: AsyncConnectionPool, lote_id: int) -> dict:
    """Progress and counts per finding type."""
    async with pool.connection() as conn:
        lote = await um(conn, "SELECT id, escopo, status, total, processados, contagens, solicitante, criado_em, atualizado_em "
                              "FROM lote_saneamento WHERE id = ?", (lote_id,))
        if lote is None:
            raise nao_encontrado("Lote")
        por_tipo = await (await conn.execute(
            "SELECT tipo, status, count(*) AS n FROM proposta WHERE lote_id = ? GROUP BY tipo, status ORDER BY tipo, status",
            (lote_id,))).fetchall()
    lote["propostas"] = por_tipo
    return lote
