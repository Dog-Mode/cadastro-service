"""Background queue with expiring claims committed through snapshot compare-and-swap."""

import asyncio
import logging

from cadastro.store.publication import synchronize
from cadastro.orquestrador.pipeline import Contexto, processar_pedido
from cadastro.orquestrador.saneamento import processar_lote

logger = logging.getLogger(__name__)

SQL_REIVINDICAR = """
UPDATE pedido SET status = 'EM_PROCESSAMENTO', bloqueado_ate = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '+5 minutes'), atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
WHERE id = (
    SELECT id FROM pedido
    WHERE status = 'RECEBIDO' OR (status = 'EM_PROCESSAMENTO' AND bloqueado_ate < strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
    ORDER BY criado_em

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
            await synchronize(ctx)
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
