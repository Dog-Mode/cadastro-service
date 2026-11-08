"""Authoritative reads; indexes never promote descriptions to confirmed attributes."""

import asyncio
from typing import Any

from psycopg_pool import AsyncConnectionPool


class RepositorioLeitura:
    """Read owned tables on every query, optionally overlaid with approved S3 publications."""

    def __init__(self, pool: AsyncConnectionPool, s3=None):
        self.pool = pool
        self.s3 = s3

    async def materiais(self) -> list[dict[str, Any]]:
        """Return current materials and per-attribute evidence in a consistent SQL snapshot."""
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = await (await conn.execute("SELECT * FROM material ORDER BY codigo")).fetchall()
            attrs = await (await conn.execute("SELECT * FROM material_atributo")).fetchall()
            evidence = await (await conn.execute(
                "SELECT * FROM evidencia WHERE entidade = 'MATERIAL' AND status = 'CONFIRMADO'"
            )).fetchall()
        by_code = {m['codigo']: dict(m, atributos={}, evidencias={}) for m in rows}
        for a in attrs:
            if a['codigo'] in by_code:
                by_code[a['codigo']]['atributos'][a['atributo']] = dict(a)
        for e in evidence:
            if e['chave'] in by_code:
                by_code[e['chave']]['evidencias'].setdefault(e['atributo'], []).append(dict(e))
        if self.s3:
            # SQL owns approved new writes; it wins over a lagging publication of the same code.
            published, absorbed = await asyncio.to_thread(self.s3.ler)
            by_code = {m['codigo']: m for m in published} | by_code
            by_code = {k: v for k, v in by_code.items() if k not in absorbed}
        return list(by_code.values())

    async def pedidos_abertos(self) -> list[dict[str, Any]]:
        """Read only open out-of-PDM requests, never arbitrary requester data."""
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                "SELECT id, texto_original, familia_fora_pdm FROM ("
                "SELECT id, texto_original, (SELECT familia FROM item_fora_pdm i "
                "WHERE i.id = p.item_fora_pdm_id) AS familia_fora_pdm FROM pedido p "
                "WHERE caminho = 'FORA_DO_PDM' AND status = 'NA_FILA_CADASTRISTA') q"
            )).fetchall()

    async def anexo(self, pedido_id: str | None) -> dict[str, str] | None:
        """Fetch the actual attachment; callers cannot substitute a different document."""
        if not pedido_id:
            return None
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT anexo_tipo, anexo_conteudo, criado_em FROM pedido WHERE id = %s", (pedido_id,)
            )).fetchone()
        if not row or not row['anexo_conteudo']:
            return None
        return {'documento': f'pedido:{pedido_id}:anexo', 'conteudo': row['anexo_conteudo'],
                'versao_data': row['criado_em'].isoformat()}
