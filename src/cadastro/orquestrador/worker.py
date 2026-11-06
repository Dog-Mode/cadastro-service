"""Background worker: the ``pedido`` table is the queue (plan D13), no broker.

Requests are claimed with ``FOR UPDATE SKIP LOCKED``, so several workers never take the same one.
A claim is a lease: a request left ``EM_PROCESSAMENTO`` by a crashed worker is taken again after the
lease expires, and the stages already done in that round are reused (see ``_saida_anterior``).
"""

import asyncio
import logging

from cadastro.orquestrador.pipeline import Contexto, processar_pedido
from cadastro.orquestrador.saneamento import processar_lote

logger = logging.getLogger(__name__)

_LEASE = "5 minutes"

SQL_REIVINDICAR = f"""
UPDATE pedido SET status = 'EM_PROCESSAMENTO', bloqueado_ate = now() + interval '{_LEASE}', atualizado_em = now()
WHERE id = (
    SELECT id FROM pedido
    WHERE status = 'RECEBIDO' OR (status = 'EM_PROCESSAMENTO' AND bloqueado_ate < now())
    ORDER BY criado_em
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
RETURNING id
"""


async def reivindicar(ctx: Contexto) -> str | None:
    """Claim the oldest pending request, or None when the queue is empty."""
    async with ctx.pool.connection() as conn:
        linha = await (await conn.execute(SQL_REIVINDICAR)).fetchone()
    return linha["id"] if linha else None


async def processar_pendentes(ctx: Contexto, maximo: int | None = None) -> int:
    """Process pending requests until the queue is empty (or ``maximo`` is reached).

    Args:
        ctx: Pipeline context.
        maximo: Optional limit (tests).

    Returns:
        How many requests were processed.
    """
    feitos = 0
    while maximo is None or feitos < maximo:
        pedido_id = await reivindicar(ctx)
        if pedido_id is None:
            break
        await processar_pedido(ctx, pedido_id)
        feitos += 1
    return feitos


async def loop_worker(ctx: Contexto, intervalo_s: float) -> None:
    """Run forever, polling the queue; errors are logged and the loop keeps going."""
    logger.info("Worker started (poll every %.1fs)", intervalo_s)
    while True:
        try:
            pedidos = await processar_pendentes(ctx)
            lote = await processar_lote(ctx)
            if not pedidos and lote is None:
                await asyncio.sleep(intervalo_s)
        except asyncio.CancelledError:
            logger.info("Worker stopped")
            raise
        except Exception as e:  # noqa: BLE001 - the worker must survive a bad iteration
            logger.error("Worker iteration failed: %s", e, exc_info=e)
            await asyncio.sleep(intervalo_s)
