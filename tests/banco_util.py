"""Database helpers for tests: load the PDM fixture and insert materials and requests."""

import json
from pathlib import Path

from cadastro.pdm.modelo import Pdm
from fabricas import pdm_amostra

_FIXTURE = Path(__file__).parent / "fixtures" / "pdm_amostra.json"


async def popular_pdm(pool) -> Pdm:
    """Insert the PDM fixture into the ``cadastro`` schema and return it."""
    d = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    async with pool.connection() as conn, conn.transaction():
        for c in d["classes"]:
            await conn.execute(
                "INSERT INTO pdm_classe VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (c["id_pdm"], c["substantivo"], c["qualificador"], c["grupo_mercadoria"], c["unidade_padrao"],
                 c["ncm"], c["criterio_identidade"]),
            )
        for a in d["atributos"]:
            await conn.execute(
                "INSERT INTO pdm_atributo VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (a["id_pdm"], a["ordem"], a["atributo"], a["obrigatorio"], a["quando_se_aplica"], a["formato"],
                 a["valores_permitidos"]),
            )
        for n in d["ncm"]:
            await conn.execute("INSERT INTO pdm_ncm (id_pdm, ncm, regra) VALUES (%s, %s, %s)", (n["id_pdm"], n["ncm"], n["regra"]))
        for u in d["unidades"]:
            await conn.execute("INSERT INTO pdm_unidade VALUES (%s, %s)", (u, u))
        for s in d["substantivos"]:
            await conn.execute("INSERT INTO pdm_substantivo VALUES (%s, %s) ON CONFLICT DO NOTHING",
                               (s["id_pdm"], s["substantivo_qualificador"]))
    return pdm_amostra()


async def inserir_material(pool, codigo: str, descricao: str, id_pdm: str | None, atributos: dict | None = None,
                           status: str = "ATIVO", referencia: str | None = None, fabricante: str | None = None,
                           unidade: str = "PC", ncm: str | None = None) -> None:
    """Insert a material and, optionally, its structured attributes (state ``confirmado``)."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO material (codigo, descricao_longa, descricao_longa_original, texto_busca, id_pdm, status, "
            "origem, referencia_fabricante, fabricante, unidade, ncm) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'BASE_LEGADA', %s, %s, %s, %s)",
            (codigo, descricao, descricao, descricao, id_pdm, status, referencia, fabricante, unidade, ncm),
        )
        for nome, valor in (atributos or {}).items():
            await conn.execute(
                "INSERT INTO material_atributo (codigo, atributo, valor_original, valor_normalizado, estado, modo) "
                "VALUES (%s, %s, %s, %s, 'confirmado', 'extraido')",
                (codigo, nome, valor, valor),
            )


async def inserir_pedido(pool, pid: str, texto: str, status: str = "RECEBIDO", solicitante: str = "rafael",
                         anexo: str | None = None) -> None:
    """Insert a request in the queue."""
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO pedido (id, origem, canal, texto_original, anexo_conteudo, solicitante_id, status) "
            "VALUES (%s, 'API', 'PORTAL', %s, %s, %s, %s)",
            (pid, texto, anexo, solicitante, status),
        )


async def linha(pool, sql: str, params: tuple = ()) -> dict | None:
    """First row of a query."""
    async with pool.connection() as conn:
        return await (await conn.execute(sql, params)).fetchone()


async def linhas(pool, sql: str, params: tuple = ()) -> list[dict]:
    """All rows of a query."""
    async with pool.connection() as conn:
        return await (await conn.execute(sql, params)).fetchall()
