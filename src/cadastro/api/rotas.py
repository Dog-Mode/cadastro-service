"""HTTP routes for requests, approved material operations and the machine-only outbox."""

import logging
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request

from cadastro.api.esquemas import (
    AplicarProposta,
    Justificativa,
    Motivo,
    NovaEquivalencia,
    NovoLote,
    NovoMaterial,
    NovoPedido,
    Resolucao,
    Resposta,
)
from cadastro.api.seguranca import (
    PAPEL_CADASTRISTA,
    PAPEL_SERVICO,
    Identidade,
    exigir_papel,
)
from cadastro.servicos import materiais, outros, pedidos, saneamento

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")

Cadastrista = Annotated[Identidade, Depends(exigir_papel(PAPEL_CADASTRISTA))]
Usuario = Cadastrista
Servico = Annotated[Identidade, Depends(exigir_papel(PAPEL_SERVICO))]
Limite = Annotated[int, Query(ge=1, le=200)]
Deslocamento = Annotated[int, Query(ge=0)]


def _pool(request: Request):
    return request.app.state.pool


# ── Requests ─────────────────────────────────────────────────────────────────


@router.post("/pedidos", status_code=202)
async def criar_pedido(corpo: NovoPedido, request: Request, quem: Usuario,
                       idempotency_key: Annotated[str | None, Header(max_length=200)] = None) -> dict:
    """Register a request; the pipeline runs in the background."""
    return await pedidos.criar(_pool(request), corpo, quem, idempotency_key)


@router.get("/pedidos/{pedido_id}")
async def obter_pedido(pedido_id: str, request: Request, quem: Usuario) -> dict:
    """Status, decision with side-by-side comparison and evidence, answers and steps."""
    return await pedidos.obter(_pool(request), pedido_id, quem)


@router.post("/pedidos/{pedido_id}/respostas", status_code=202)
async def responder(pedido_id: str, corpo: Resposta, request: Request, quem: Usuario) -> dict:
    """Answer to "falta informação" (or "não sei")."""
    return await pedidos.responder(_pool(request), pedido_id, corpo, quem)


@router.post("/pedidos/{pedido_id}/cancelar")
async def cancelar(pedido_id: str, corpo: Motivo, request: Request, quem: Usuario) -> dict:
    """Cancel a request (status CANCELADO)."""
    return await pedidos.cancelar(_pool(request), pedido_id, corpo.motivo, quem)


@router.post("/pedidos/{pedido_id}/resolucoes")
async def resolver(pedido_id: str, corpo: Resolucao, request: Request, quem: Cadastrista) -> dict:
    """The cadastrista resolves a queued request."""
    return await pedidos.resolver(_pool(request), pedido_id, corpo, quem)


@router.get("/filas/{fila}")
async def fila(fila: str, request: Request, quem: Cadastrista, id_pdm: str | None = None, urgencia: str | None = None,
               limite: Limite = 50, deslocamento: Deslocamento = 0) -> dict:
    """Requests waiting in one cadastrista queue."""
    return await pedidos.fila(_pool(request), fila, id_pdm, urgencia, limite, deslocamento)


# ── Materials ────────────────────────────────────────────────────────────────


@router.post("/materiais", status_code=201)
async def criar_material(corpo: NovoMaterial, request: Request, quem: Cadastrista) -> dict:
    """Create a material from a queued request, after validation."""
    return await materiais.criar(request.app.state.ctx, corpo, quem)


@router.put("/materiais/{codigo}")
async def aplicar_proposta(codigo: str, corpo: AplicarProposta, request: Request, quem: Cadastrista) -> dict:
    """Apply an approved proposal (correction, enrichment, duplicate blocking)."""
    return await materiais.aplicar_proposta(request.app.state.ctx, codigo, corpo, quem)


@router.get("/materiais/{codigo}")
async def obter_material(codigo: str, request: Request, quem: Usuario) -> dict:
    """Material with attribute states, evidence and links."""
    return await materiais.obter(request.app.state.ctx, codigo)


# ── Equivalences and proposals ───────────────────────────────────────────────


@router.post("/equivalencias", status_code=201)
async def criar_equivalencia(corpo: NovaEquivalencia, request: Request, quem: Cadastrista) -> dict:
    """Record an equivalence; never merges codes."""
    return await outros.criar_equivalencia(_pool(request), corpo, quem)


@router.post("/equivalencias/{vinculo_id}/desativar")
async def desativar_equivalencia(vinculo_id: int, corpo: Motivo, request: Request, quem: Cadastrista) -> dict:
    """Deactivate a link."""
    return await outros.desativar_equivalencia(_pool(request), vinculo_id, corpo.motivo, quem)


@router.get("/propostas")
async def listar_propostas(request: Request, quem: Cadastrista, status: str | None = None, tipo: str | None = None,
                           alvo: str | None = None, lote_id: int | None = None,
                           limite: Limite = 50, deslocamento: Deslocamento = 0) -> dict:
    """Proposals with history."""
    return await outros.listar_propostas(_pool(request), status, tipo, alvo, lote_id, limite, deslocamento)


@router.post("/propostas/{proposta_id}/aprovar")
async def aprovar_proposta(proposta_id: int, corpo: Justificativa, request: Request, quem: Cadastrista) -> dict:
    """Approve a suggested proposal."""
    return await outros.decidir_proposta(_pool(request), proposta_id, True, corpo.justificativa, quem)


@router.post("/propostas/{proposta_id}/rejeitar")
async def rejeitar_proposta(proposta_id: int, corpo: Justificativa, request: Request, quem: Cadastrista) -> dict:
    """Reject a suggested proposal."""
    return await outros.decidir_proposta(_pool(request), proposta_id, False, corpo.justificativa, quem)


# ── Saneamento ───────────────────────────────────────────────────────────────


@router.post("/saneamento/lotes", status_code=202)
async def criar_lote(corpo: NovoLote, request: Request, quem: Cadastrista) -> dict:
    """Queue a saneamento batch; it produces proposals, never writes materials."""
    return await saneamento.criar_lote(_pool(request), corpo.id_pdm, corpo.codigos, corpo.limite, quem)


@router.get("/saneamento/lotes/{lote_id}")
async def obter_lote(lote_id: int, request: Request, quem: Cadastrista) -> dict:
    """Progress and proposals of a batch."""
    return await saneamento.obter_lote(_pool(request), lote_id)


# ── Outbox (worker-service only) ──────────────────────────────────────────────


@router.get("/eventos")
async def eventos(request: Request, quem: Servico, status: Annotated[str, Query(pattern="^pendente$")] = "pendente",
                  limite: Annotated[int, Query(ge=1, le=500)] = 100) -> dict:
    """Pending outbox events, oldest first."""
    return await outros.eventos_pendentes(_pool(request), limite)


@router.post("/eventos/{evento_id}/ack")
async def confirmar_evento(evento_id: int, request: Request, quem: Servico) -> dict:
    """Acknowledge one event (idempotent)."""
    return await outros.confirmar_evento(_pool(request), evento_id)


@router.get("/pdm")
async def schema_pdm(request: Request, quem: Usuario) -> dict:
    """Read the loaded authoritative schema after gateway identity validation."""
    return request.app.state.consulta_pdm.schema


@router.get("/pdm/classes")
async def buscar_classes(request: Request, quem: Usuario,
                         q: Annotated[str, Query(min_length=1, max_length=500)],
                         limite: Annotated[int, Query(ge=1, le=20)] = 10) -> list[dict]:
    """Retrieve class hypotheses without confirming identity or classification."""
    from cadastro_rag.retrieval import BackendUnavailableError
    from cadastro.api.erros import ErroApi
    try:
        return await asyncio.to_thread(request.app.state.consulta_pdm.buscar, q, limite)
    except BackendUnavailableError as exc:
        logger.warning("PDM semantic search unavailable: type=%s", type(exc).__name__)
        raise ErroApi(503, "BUSCA_SEMANTICA_INDISPONIVEL", "A busca semântica está indisponível. Tente novamente.") from None
