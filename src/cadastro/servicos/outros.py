"""Proposals, equivalence links and the outbox read by the worker-service."""

import logging

from cadastro.store.snapshot import SnapshotStore as AsyncConnectionPool

from cadastro.api.erros import ErroApi
from cadastro.api.esquemas import NovaEquivalencia
from cadastro.api.seguranca import Identidade
from cadastro.servicos.comum import conflito, jsonb, nao_encontrado, todos, um

logger = logging.getLogger(__name__)


async def listar_propostas(pool: AsyncConnectionPool, status: str | None, tipo: str | None, alvo: str | None,
                           lote_id: int | None, limite: int, deslocamento: int) -> dict:
    """Proposals with their history (suggested → reviewed → approved/rejected → applied)."""
    filtros, params = ["true"], []
    for coluna, valor in (("status", status), ("tipo", tipo), ("alvo", alvo), ("lote_id", lote_id)):
        if valor is not None:
            filtros.append(f"{coluna} = ?")
            params.append(valor)
    where = " AND ".join(filtros)
    async with pool.connection() as conn:
        total = (await um(conn, f"SELECT count(*) AS n FROM proposta WHERE {where}", tuple(params)))["n"]
        itens = await todos(conn, f"SELECT * FROM proposta WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
                            (*params, limite, deslocamento))
        ids = [i["id"] for i in itens]
        historico = await todos(conn, "SELECT proposta_id, status_de, status_para, autor, justificativa, criado_em "
                                      "FROM proposta_historico WHERE proposta_id IN (SELECT value FROM json_each(?)) ORDER BY id", (ids,))
    for i in itens:
        i["historico"] = [h for h in historico if h["proposta_id"] == i["id"]]
    return {"total": total, "itens": itens}


async def decidir_proposta(pool: AsyncConnectionPool, pid: int, aprovar: bool, justificativa: str, quem: Identidade) -> dict:
    """Approve or reject a suggested proposal. Approving does not apply it (that is ``PUT /v1/materiais``)."""
    novo = "APROVADA" if aprovar else "REJEITADA"
    async with pool.connection() as conn, conn.transaction():
        p = await um(conn, "SELECT * FROM proposta WHERE id = ?", (pid,))
        if p is None:
            raise nao_encontrado("Proposta")
        if p["status"] != "SUGERIDA":
            raise conflito("PROPOSTA_JA_DECIDIDA", "A proposta não está SUGERIDA")
        versao = None
        if aprovar and p["tipo"] != "CLASSE_NOVA_PDM":
            m = await um(conn, "SELECT versao FROM material WHERE codigo = ?", (p["alvo"],))
            versao = m["versao"] if m else None
        await conn.execute(
            "UPDATE proposta SET status = ?, revisor = ?, justificativa = ?, "
            "versao_material = COALESCE(versao_material, ?), atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE id = ?",
            (novo, quem.usuario_id, justificativa, versao, pid),
        )
        await conn.execute("INSERT INTO proposta_historico (proposta_id, status_de, status_para, autor, justificativa) "
                           "VALUES (?, 'SUGERIDA', ?, ?, ?)", (pid, novo, quem.usuario_id, justificativa))
    return {"proposta_id": pid, "status": novo}


async def criar_equivalencia(pool: AsyncConnectionPool, corpo: NovaEquivalencia, quem: Identidade) -> dict:
    """Record an equivalence or an approved substitution; the codes stay separate."""
    if corpo.codigo_a == corpo.codigo_b:
        raise ErroApi(422, "ENTRADA_INVALIDA", "Um material não é equivalente a si mesmo")
    async with pool.connection() as conn, conn.transaction():
        achados = await todos(conn, "SELECT codigo FROM material WHERE codigo IN (SELECT value FROM json_each(?))", ([corpo.codigo_a, corpo.codigo_b],))
        if len(achados) != 2:
            raise nao_encontrado("Material")
        existe = await um(conn, "SELECT id FROM vinculo_material WHERE status = 'ATIVO' AND tipo = ? AND "
                                "((codigo_a = ? AND codigo_b = ?) OR (codigo_a = ? AND codigo_b = ?))",
                          (corpo.tipo, corpo.codigo_a, corpo.codigo_b, corpo.codigo_b, corpo.codigo_a))
        if existe:
            raise conflito("VINCULO_JA_ATIVO", "Já existe vínculo ativo entre os dois materiais")
        linha = await um(conn, "INSERT INTO vinculo_material (codigo_a, codigo_b, tipo, condicoes, evidencia, status, autor) "
                               "VALUES (?, ?, ?, ?, ?, 'ATIVO', ?) RETURNING id",
                         (corpo.codigo_a, corpo.codigo_b, corpo.tipo, corpo.condicoes, jsonb(corpo.evidencia), quem.usuario_id))
    return {"id": linha["id"], "status": "ATIVO"}


async def desativar_equivalencia(pool: AsyncConnectionPool, vid: int, motivo: str, quem: Identidade) -> dict:
    """Deactivate a link (status change; the record stays)."""
    async with pool.connection() as conn, conn.transaction():
        v = await um(conn, "SELECT status FROM vinculo_material WHERE id = ?", (vid,))
        if v is None:
            raise nao_encontrado("Vínculo")
        if v["status"] != "ATIVO":
            raise conflito("VINCULO_JA_INATIVO", "O vínculo já está inativo")
        await conn.execute("UPDATE vinculo_material SET status = 'INATIVO', motivo_desativacao = ?, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') "
                           "WHERE id = ?", (motivo, vid))
    logger.info("Link %s deactivated by %s", vid, quem.usuario_id)
    return {"id": vid, "status": "INATIVO"}


async def eventos_pendentes(pool: AsyncConnectionPool, limite: int) -> dict:
    """Pending outbox events in order; each delivery counts an attempt (contract 4d)."""
    async with pool.connection() as conn, conn.transaction():
        itens = await todos(
            conn,
            "UPDATE outbox_evento SET tentativas = tentativas + 1 WHERE evento_id IN ("
            "SELECT evento_id FROM outbox_evento WHERE status = 'PENDENTE' ORDER BY evento_id LIMIT ?) "
            "RETURNING evento_id, tipo, criado_em AS ocorrido_em, chave, versao, dados",
            (limite,),
        )
    itens.sort(key=lambda e: e["evento_id"])
    return {"eventos": itens}


async def confirmar_evento(pool: AsyncConnectionPool, evento_id: int) -> dict:
    """Mark one event as delivered; repeating the ack changes nothing."""
    async with pool.connection() as conn:
        linha = await um(conn, "UPDATE outbox_evento SET status = 'ENTREGUE', entregue_em = COALESCE(entregue_em, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')) "
                               "WHERE evento_id = ? RETURNING evento_id, status", (evento_id,))
    if linha is None:
        raise nao_encontrado("Evento")
    return linha
