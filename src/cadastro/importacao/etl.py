"""Import the ETL seed into a new durable CSV snapshot without modifying its source."""

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import json

from cadastro.store.snapshot import SnapshotStore, projection
from cadastro.store.eventos import SQL_INSERIR_EVENTO, dados_material, parametros_evento

logger = logging.getLogger(__name__)

# The challenge says the last 15 records of the base are real products (plan REQ-32).
_REGISTROS_REAIS = 15
_SEPARADOR_VALORES = " | "


class ImportacaoInvalida(RuntimeError):
    """The seed cannot be imported (already imported, or the SQLite is not an ETL output)."""


def _linhas(origem: sqlite3.Connection, sql: str) -> list[dict[str, Any]]:
    origem.row_factory = sqlite3.Row
    return [dict(r) for r in origem.execute(sql)]


def _valores(texto: str | None) -> list[str] | None:
    if not texto or not texto.strip():
        return None
    return [v.strip() for v in texto.split(_SEPARADOR_VALORES.strip()) if v.strip()]


def _importar_pdm(origem: sqlite3.Connection, cur: sqlite3.Cursor) -> None:
    classes = _linhas(origem, "SELECT * FROM pdm_classe")
    cur.executemany(
        "INSERT INTO pdm_classe VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (c["id_pdm"], c["substantivo"], c["qualificador"], c["grupo_mercadoria"],
             c["unidade_padrao"], c["ncm"], c["criterio_identidade"])
            for c in classes
        ],
    )
    cur.executemany(
        "INSERT INTO pdm_atributo VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (a["id_pdm"], int(a["ordem"]), a["atributo"], a["obrigatorio"] == "S",
             a["quando_se_aplica"], a["formato"], json.dumps(_valores(a["valores_permitidos"]), ensure_ascii=False))
            for a in _linhas(origem, "SELECT * FROM pdm_atributo")
        ],
    )
    cur.executemany(
        "INSERT INTO pdm_ncm (id_pdm, ncm, regra) VALUES (?, ?, ?)",
        [(n["id_pdm"], n["ncm"], n["regra"]) for n in _linhas(origem, "SELECT * FROM pdm_ncm")],
    )
    cur.executemany(
        "INSERT INTO pdm_unidade VALUES (?, ?)",
        [(u["unidade"], u["descricao"]) for u in _linhas(origem, "SELECT * FROM pdm_unidade")],
    )
    cur.executemany(
        "INSERT INTO pdm_grupo VALUES (?, ?)",
        [(g["grupo_mercadoria"], g["descricao"]) for g in _linhas(origem, "SELECT * FROM pdm_grupo")],
    )
    cur.executemany(
        "INSERT INTO pdm_substantivo VALUES (?, ?) ON CONFLICT DO NOTHING",
        [(s["id_pdm"], s["substantivo_qualificador"])
         for s in _linhas(origem, "SELECT * FROM pdm_substantivo")],
    )
    cur.executemany(
        "INSERT INTO pdm_regra VALUES (?, ?)",
        [(i, r["regra"]) for i, r in enumerate(_linhas(origem, "SELECT * FROM pdm_regra"), 1)],
    )
    logger.info("Imported PDM: %d classes", len(classes))


def _importar_materiais(origem: sqlite3.Connection, cur: sqlite3.Cursor) -> int:
    materiais = _linhas(
        origem,
        "SELECT m.*, r.DESCRICAO_LONGA AS descricao_longa_original, r.fonte_linha "
        "FROM material m JOIN raw_material r ON r.CODIGO_MATERIAL = m.codigo_material "
        "ORDER BY r.fonte_linha",
    )
    reais = {m["codigo_material"] for m in materiais[-_REGISTROS_REAIS:]}
    status = {m["codigo_material"]: m["status"] for m in materiais}
    linhas = []
    for m in materiais:
        sub = m["substituto_indicado"]
        # Only a substitute that exists and is active becomes a structured pointer.
        ativo = sub if sub and status.get(sub) == "ATIVO" and m["status"] == "BLOQUEADO" else None
        linhas.append((
            m["codigo_material"], m["descricao_longa"], m["descricao_longa_original"],
            m["descricao_curta"], m["texto_busca"], m["unidade"], m["ncm"], m["grupo_mercadoria"],
            m["fabricante"], m["referencia_fabricante"], m["centro"], m["status"], sub, ativo,
            m["id_pdm_proposto"], m["classe_regra"], m["codigo_material"] in reais,
        ))
    cur.executemany(
        "INSERT INTO material (codigo, descricao_longa, descricao_longa_original, descricao_curta, "
        "texto_busca, unidade, ncm, grupo_mercadoria, fabricante, referencia_fabricante, centro, "
        "status, substituto_indicado, codigo_ativo, id_pdm, classe_regra, registro_real, origem) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'BASE_LEGADA')",
        linhas,
    )
    cur.execute("SELECT * FROM material ORDER BY codigo")
    eventos = [
        parametros_evento("material.criado", r["codigo"], r["versao"], dados_material(r, []))
        for r in cur.fetchall()
    ]
    cur.executemany(SQL_INSERIR_EVENTO, eventos)
    logger.info("Imported %d materials (%d real), %d outbox events", len(linhas), len(reais), len(eventos))
    return len(linhas)


def _importar_pedidos(origem: sqlite3.Connection, cur: sqlite3.Cursor) -> None:
    pedidos = _linhas(
        origem,
        "SELECT r.ID_PEDIDO, r.CANAL, r.TEXTO_SOLICITACAO, r.TIPO_ANEXO, r.CONTEUDO_ANEXO, r.CENTRO, "
        "r.URGENCIA FROM raw_pedido r ORDER BY r.fonte_linha",
    )
    # Seed requests are examples for demos and tests; they are not queued for processing.
    cur.executemany(
        "INSERT INTO pedido (id, origem, canal, texto_original, anexo_tipo, anexo_conteudo, centro, "
        "urgencia, status) VALUES (?, 'CARGA_INICIAL', ?, ?, ?, ?, ?, ?, 'IMPORTADO')",
        [(p["ID_PEDIDO"], p["CANAL"], p["TEXTO_SOLICITACAO"], p["TIPO_ANEXO"], p["CONTEUDO_ANEXO"],
          p["CENTRO"], p["URGENCIA"]) for p in pedidos],
    )
    cur.executemany(
        "INSERT INTO pedido_anexo_campo VALUES (?, ?, ?, ?, ?, ?)",
        [(c["id_pedido"], c["ordem"], c["chave_original"], c["chave"], c["valor_original"], c["valor"])
         for c in _linhas(origem, "SELECT * FROM pedido_anexo_campo")],
    )
    logger.info("Imported %d seed requests", len(pedidos))


def _importar_historico(origem: sqlite3.Connection, cur: sqlite3.Cursor) -> None:
    cur.executemany(
        "INSERT INTO transformacao (entidade, chave, campo, valor_original, valor_normalizado, regra) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(t["entidade"], t["chave"], t["campo"], t["valor_original"], t["valor_normalizado"], t["regra"])
         for t in _linhas(origem, "SELECT * FROM transformacao")],
    )
    cur.executemany(
        "INSERT INTO flag (entidade, chave, tipo, severidade, detalhe) VALUES (?, ?, ?, ?, ?)",
        [(f["entidade"], f["chave"], f["tipo"], f["severidade"], f["detalhe"])
         for f in _linhas(origem, "SELECT * FROM flag")],
    )


async def importar(sqlite_path: Path, store: SnapshotStore) -> int:
    """Publish a new seed snapshot; initialization never replaces existing data."""
    if not sqlite_path.is_file():
        raise ImportacaoInvalida(f"arquivo não encontrado: {sqlite_path}")

    def build():
        origem = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
        conn = projection()
        try:
            cur = conn.cursor()
            _importar_pdm(origem, cur)
            total = _importar_materiais(origem, cur)
            _importar_pedidos(origem, cur)
            _importar_historico(origem, cur)
            cur.execute("UPDATE sequence SET value = max(value, (SELECT COALESCE(max(CAST(codigo AS INTEGER)), 0) FROM material)) WHERE name = 'material_codigo_seq'")
            conn.commit()
            return conn, total
        except sqlite3.Error:
            conn.close()
            raise ImportacaoInvalida("o arquivo não parece ser a saída do etl-materiais") from None
        finally:
            origem.close()

    conn, total = await asyncio.to_thread(build)
    try:
        await store.initialize(conn)
        return total
    finally:
        conn.close()


def main() -> None:
    """Publish the ETL seed at CADASTRO_STORAGE_URI."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Importa a carga inicial do ETL (uma única vez).")
    parser.add_argument("--sqlite", type=Path, required=True, help="materiais.sqlite gerado pelo etl/")
    args = parser.parse_args()
    uri = os.environ.get("CADASTRO_STORAGE_URI", "").strip()
    if not uri:
        logger.critical("Configure CADASTRO_STORAGE_URI (veja .env.example)")
        sys.exit(1)
    asyncio.run(importar(args.sqlite, SnapshotStore.from_uri(uri)))
