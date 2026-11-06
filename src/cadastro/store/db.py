"""Connection pool and schema migrations for the ``cadastro`` schema."""

import logging
from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

logger = logging.getLogger(__name__)

SCHEMA = "cadastro"
# Arbitrary constant so only one process applies migrations at a time.
_MIGRACAO_LOCK = 4_202_611


async def criar_pool(url: str, max_size: int = 10) -> AsyncConnectionPool:
    """Open a pool whose connections use the ``cadastro`` schema and return dict rows.

    Args:
        url: PostgreSQL connection URL.
        max_size: Maximum number of connections.

    Returns:
        The open pool.
    """
    pool = AsyncConnectionPool(
        url,
        min_size=1,
        max_size=max_size,
        open=False,
        kwargs={"row_factory": dict_row, "options": f"-c search_path={SCHEMA}"},
    )
    await pool.open(wait=True, timeout=30)
    return pool


def _arquivos_migracao() -> list[tuple[str, str]]:
    pasta = resources.files("cadastro.store.migracoes")
    arquivos = sorted(p for p in pasta.iterdir() if p.name.endswith(".sql"))
    return [(p.name.removesuffix(".sql"), p.read_text(encoding="utf-8")) for p in arquivos]


async def aplicar_migracoes(conn: AsyncConnection) -> list[str]:
    """Apply pending migrations in order, each in its own transaction.

    Args:
        conn: Connection with ``search_path`` set to the ``cadastro`` schema.

    Returns:
        Names of the migrations applied now.
    """
    aplicadas: list[str] = []
    await conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRACAO_LOCK,))
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migracao ("
            "versao text PRIMARY KEY, aplicada_em timestamptz NOT NULL DEFAULT now())"
        )
        await conn.commit()
        cur = await conn.execute("SELECT versao FROM schema_migracao")
        feitas = {r["versao"] for r in await cur.fetchall()}
        for nome, sql in _arquivos_migracao():
            if nome in feitas:
                continue
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_migracao (versao) VALUES (%s)", (nome,))
            logger.info("Applied migration %s", nome)
            aplicadas.append(nome)
    finally:
        await conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRACAO_LOCK,))
        await conn.commit()
    return aplicadas
