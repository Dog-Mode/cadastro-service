"""One-off ETL seed import into a private CSV archive; never opens a persistent runtime DB."""

import argparse
import asyncio
import os
import sqlite3
from pathlib import Path

from cadastro.importacao.etl import (
    ImportacaoInvalida,
    _importar_historico,
    _importar_materiais,
    _importar_pdm,
    _importar_pedidos,
)
from cadastro.store.csv_store import CsvPool, SnapshotStorage, _parameter, translate


class Cursor:
    def __init__(self, db):
        self.db, self.current = db, None

    def execute(self, sql, params=()):
        self.current = self.db.execute(
            translate(sql), tuple(_parameter(p) for p in params)
        )
        return self

    def executemany(self, sql, rows):
        self.db.executemany(
            translate(sql), [tuple(_parameter(p) for p in row) for row in rows]
        )

    def fetchone(self):
        row = self.current.fetchone()
        return dict(row) if row else None

    def fetchall(self):
        return [dict(row) for row in self.current.fetchall()]


async def importar_csv(seed: Path, uri: str):
    pool = await CsvPool(SnapshotStorage(uri)).open()
    try:
        async with pool.connection() as conn:
            if pool.etag is not None:
                raise ImportacaoInvalida("a carga inicial já foi importada")
            source = sqlite3.connect(seed.resolve().as_uri() + "?mode=ro", uri=True)
            source.row_factory = sqlite3.Row
            try:
                cursor = Cursor(conn.db)
                _importar_pdm(source, cursor)
                count = _importar_materiais(source, cursor)
                _importar_pedidos(source, cursor)
                _importar_historico(source, cursor)
            except sqlite3.OperationalError:
                raise ImportacaoInvalida(
                    "o arquivo não parece ser a saída do ETL"
                ) from None
            finally:
                source.close()
        return count
    finally:
        await pool.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", type=Path, required=True)
    args = parser.parse_args()
    uri = os.environ.get("CADASTRO_ESTADO_URI", "")
    if not uri:
        parser.error("Configure CADASTRO_ESTADO_URI")
    asyncio.run(importar_csv(args.sqlite, uri))
