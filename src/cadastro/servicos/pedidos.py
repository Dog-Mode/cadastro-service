"""Use cases on requests: create, read, answer, cancel, resolve, queues."""

import hashlib
import logging

from cadastro.store.snapshot import SnapshotStore as AsyncConnectionPool

from cadastro.api.erros import ErroApi
from cadastro.api.esquemas import NovoPedido, Resolucao, Resposta
from cadastro.api.seguranca import PAPEL_CADASTRISTA, Identidade
from cadastro.orquestrador.pipeline import FILA_ITEM_NOVO, FILAS
from cadastro.servicos.comum import conflito, evento, jsonb, nao_encontrado, todos, um

logger = logging.getLogger(__name__)

_ABERTOS = ("RECEBIDO", "EM_PROCESSAMENTO", "AGUARDANDO_SOLICITANTE", "NA_FILA_CADASTRISTA")


def _hash(corpo: NovoPedido) -> str:
    return hashlib.sha256(corpo.model_dump_json().encode()).hexdigest()


async def criar(pool: AsyncConnectionPool, corpo: NovoPedido, quem: Identidade, chave: str | None) -> dict:
    """Register a request in the queue; the same ``Idempotency-Key`` with the same body returns it again."""
    if chave:
        chave = hashlib.sha256(f"{quem.usuario_id}\0{chave}".encode()).hexdigest()
    async with pool.connection() as conn, conn.transaction():
        if chave:
            existente = await um(conn, "SELECT id, status, idempotency_hash FROM pedido WHERE idempotency_key = ?", (chave,))
            if existente:
                if existente["idempotency_hash"] != _hash(corpo):
                    raise conflito("IDEMPOTENCIA_CONFLITANTE", "Chave de idempotência já usada com outro conteúdo")
                return {"pedido_id": existente["id"], "status": existente["status"]}
        numero = (await um(conn, "UPDATE sequence SET value = value + 1 WHERE name = 'pedido_numero_seq' RETURNING value AS n"))["n"]
        pid = f"CAD-{numero:08d}"
        await conn.execute(
            "INSERT INTO pedido (id, origem, canal, texto_original, anexo_tipo, anexo_conteudo, centro, urgencia, "
            "solicitante_id, status, idempotency_key, idempotency_hash) "
            "VALUES (?, 'API', ?, ?, ?, ?, ?, ?, ?, 'RECEBIDO', ?, ?)",
            (pid, corpo.canal, corpo.texto, corpo.anexo.tipo if corpo.anexo else None,
             corpo.anexo.conteudo if corpo.anexo else None, corpo.centro, corpo.urgencia, quem.usuario_id,
             chave, _hash(corpo) if chave else None),
        )
        if corpo.anexo and corpo.anexo.tipo == "FICHA TECNICA":
            await _campos_anexo(conn, pid, corpo.anexo.conteudo)
    logger.info("Request %s received through %s", pid, corpo.canal)
    return {"pedido_id": pid, "status": "RECEBIDO"}


async def _campos_anexo(conn, pid: str, conteudo: str) -> None:
    """Split a technical sheet into ``Chave: valor`` pairs (originals kept), like the ETL seed."""
    from cadastro.normaliza.texto import normalize_text

    ordem = 0
    for linha in conteudo.splitlines():
        if ":" not in linha:
            continue
        chave, valor = (p.strip() for p in linha.split(":", 1))
        if not chave or len(chave) > 60:
            continue
        ordem += 1
        await conn.execute(
            "INSERT INTO pedido_anexo_campo VALUES (?, ?, ?, ?, ?, ?)",
            (pid, ordem, chave, normalize_text(chave)[0], valor, normalize_text(valor)[0]),
        )


async def _pedido_visivel(conn, pid: str, quem: Identidade, para_atualizar: bool = False) -> dict:
    """Load a request for the cadastral User; other identities require original authorship."""
    sufixo = "" if para_atualizar else ""
    pedido = await um(conn, f"SELECT * FROM pedido WHERE id = ?{sufixo}", (pid,))
    if pedido is None:
        raise nao_encontrado("Pedido")
    if quem.papel != PAPEL_CADASTRISTA and pedido["solicitante_id"] != quem.usuario_id:
        raise ErroApi(403, "PROIBIDO", "Perfil sem permissão")
    return pedido


async def obter(pool: AsyncConnectionPool, pid: str, quem: Identidade) -> dict:
    """Request with its latest decision (side-by-side comparison, evidence), answers and steps."""
    async with pool.connection() as conn:
        p = await _pedido_visivel(conn, pid, quem)
        decisao = await um(conn, "SELECT saida, especificacao, comparacoes, validacao, pergunta, responsavel, criado_em "
                                 "FROM decisao WHERE pedido_id = ? ORDER BY id DESC LIMIT 1", (pid,))
        respostas = await todos(conn, "SELECT rodada, resposta, nao_sei, atributo, criado_em FROM pedido_resposta "
                                      "WHERE pedido_id = ? ORDER BY id", (pid,))
        etapas = await todos(conn, "SELECT rodada, etapa, tentativa, status, erro_codigo, duracao_ms, criado_em "
                                   "FROM execucao_etapa WHERE pedido_id = ? ORDER BY id", (pid,))
    return {
        "pedido_id": p["id"], "status": p["status"], "fila": p["fila"], "caminho": p["caminho"],
        "id_pdm": p["id_pdm"], "saida": p["saida"], "codigo_material": p["codigo_material"],
        "rodada": p["rodada"], "canal": p["canal"], "texto_original": p["texto_original"],
        "pergunta_pendente": decisao["pergunta"] if decisao and p["status"] == "AGUARDANDO_SOLICITANTE" else None,
        "decisao": decisao, "respostas": respostas, "etapas": etapas,
    }


async def responder(pool: AsyncConnectionPool, pid: str, corpo: Resposta, quem: Identidade) -> dict:
    """The requester's answer re-enters the pipeline as a complement of the original (ITERA)."""
    if not corpo.nao_sei and not (corpo.resposta or "").strip():
        raise ErroApi(422, "ENTRADA_INVALIDA", "Informe a resposta ou nao_sei")
    async with pool.connection() as conn, conn.transaction():
        p = await _pedido_visivel(conn, pid, quem, para_atualizar=True)
        if p["solicitante_id"] != quem.usuario_id:
            raise ErroApi(403, "PROIBIDO", "Só o solicitante responde ao próprio pedido")
        if p["status"] != "AGUARDANDO_SOLICITANTE":
            raise conflito("PEDIDO_NAO_AGUARDA_RESPOSTA", "O pedido não está aguardando resposta")
        rodada = p["rodada"] + 1
        await conn.execute(
            "INSERT INTO pedido_resposta (pedido_id, rodada, resposta, nao_sei, atributo, autor) VALUES (?, ?, ?, ?, ?, ?)",
            (pid, rodada, corpo.resposta, corpo.nao_sei, corpo.atributo, quem.usuario_id),
        )
        await conn.execute("UPDATE pedido SET status = 'RECEBIDO', rodada = ?, versao = versao + 1, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') "
                           "WHERE id = ?", (rodada, pid))
    return {"pedido_id": pid, "status": "RECEBIDO", "rodada": rodada}


async def cancelar(pool: AsyncConnectionPool, pid: str, motivo: str, quem: Identidade) -> dict:
    """Cancel = status change; the record stays."""
    async with pool.connection() as conn, conn.transaction():
        p = await _pedido_visivel(conn, pid, quem, para_atualizar=True)
        if p["status"] not in _ABERTOS or p["status"] == "EM_PROCESSAMENTO":
            raise conflito("PEDIDO_NAO_CANCELAVEL", "O pedido não pode ser cancelado neste estado")
        await conn.execute("UPDATE pedido SET status = 'CANCELADO', fila = NULL, versao = versao + 1, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') "
                           "WHERE id = ?", (pid,))
        await conn.execute("INSERT INTO decisao (pedido_id, rodada, saida, pergunta, responsavel) VALUES (?, ?, 'CANCELADO', ?, ?)",
                           (pid, p["rodada"], motivo, quem.usuario_id))
        if p["caminho"] == "FORA_DO_PDM" and p["status"] == "NA_FILA_CADASTRISTA":
            await evento(conn, "pedido.encerrado", pid, p["versao"] + 1, {"status": "CANCELADO", "texto_normalizado": "", "atributos": []})
    return {"pedido_id": pid, "status": "CANCELADO"}


async def resolver(pool: AsyncConnectionPool, pid: str, corpo: Resolucao, quem: Identidade) -> dict:
    """The cadastrista resolves a queued request."""
    async with pool.connection() as conn, conn.transaction():
        p = await _pedido_visivel(conn, pid, quem, para_atualizar=True)
        if p["status"] != "NA_FILA_CADASTRISTA":
            raise conflito("PEDIDO_FORA_DA_FILA", "O pedido não está na fila da cadastrista")
        if corpo.acao == "USAR_CODIGO":
            m = await um(conn, "SELECT status FROM material WHERE codigo = ?", (corpo.codigo or "",))
            if not m or m["status"] != "ATIVO":
                raise ErroApi(422, "CODIGO_INVALIDO", "Informe um código de material ATIVO")
            novo = {"status": "CONCLUIDO", "fila": None, "saida": "JA_EXISTE", "codigo": corpo.codigo}
        elif corpo.acao == "TRATAR_COMO_NOVO":
            if p["fila"] == "SEM_PDM":
                raise ErroApi(422, "ACAO_INVALIDA", "Item fora do PDM: cadastre com padrão mínimo (POST /v1/materiais)")
            novo = {"status": "NA_FILA_CADASTRISTA", "fila": FILA_ITEM_NOVO, "saida": "ITEM_NOVO", "codigo": None}
        elif corpo.acao == "DEVOLVER":
            if not (corpo.pergunta or "").strip():
                raise ErroApi(422, "ENTRADA_INVALIDA", "Informe a pergunta ao solicitante")
            novo = {"status": "AGUARDANDO_SOLICITANTE", "fila": None, "saida": "FALTA_INFORMACAO", "codigo": None}
        else:  # REPROCESSAR
            novo = {"status": "RECEBIDO", "fila": None, "saida": None, "codigo": None}
        rodada = p["rodada"] + (1 if corpo.acao == "REPROCESSAR" else 0)
        await conn.execute(
            "UPDATE pedido SET status = ?, fila = ?, saida = ?, codigo_material = ?, rodada = ?, "
            "versao = versao + 1, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE id = ?",
            (novo["status"], novo["fila"], novo["saida"], novo["codigo"], rodada, pid),
        )
        await conn.execute(
            "INSERT INTO decisao (pedido_id, rodada, saida, comparacoes, pergunta, responsavel) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pid, p["rodada"], f"RESOLUCAO_{corpo.acao}", jsonb({"justificativa": corpo.justificativa, "codigo": corpo.codigo}),
             corpo.pergunta, quem.usuario_id),
        )
        if p["caminho"] == "FORA_DO_PDM" and novo["status"] != "NA_FILA_CADASTRISTA":
            await evento(conn, "pedido.encerrado", pid, p["versao"] + 1, {"status": novo["status"], "texto_normalizado": "", "atributos": []})
    return {"pedido_id": pid, **{k: v for k, v in novo.items() if k != "codigo"}, "codigo_material": novo["codigo"]}


async def fila(pool: AsyncConnectionPool, nome: str, id_pdm: str | None, urgencia: str | None,
               limite: int, deslocamento: int) -> dict:
    """Requests waiting for the cadastrista in one queue."""
    if nome not in FILAS:
        raise nao_encontrado("Fila")
    filtros, params = ["status = 'NA_FILA_CADASTRISTA'", "fila = ?"], [nome]
    if id_pdm:
        filtros.append("id_pdm = ?")
        params.append(id_pdm)
    if urgencia:
        filtros.append("urgencia = ?")
        params.append(urgencia)
    where = " AND ".join(filtros)
    async with pool.connection() as conn:
        total = (await um(conn, f"SELECT count(*) AS n FROM pedido WHERE {where}", tuple(params)))["n"]
        itens = await todos(
            conn,
            f"SELECT id AS pedido_id, canal, urgencia, id_pdm, saida, texto_original, criado_em FROM pedido "
            f"WHERE {where} ORDER BY CASE urgencia WHEN 'EMERGENCIAL' THEN 0 WHEN 'ALTA' THEN 1 ELSE 2 END, criado_em "
            f"LIMIT ? OFFSET ?",
            (*params, limite, deslocamento),
        )
    return {"fila": nome, "total": total, "itens": itens}
