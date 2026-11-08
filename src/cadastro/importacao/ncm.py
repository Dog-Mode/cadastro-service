"""Loads the official NCM table (Portal Único Siscomex, módulo Classif) into ``ncm_oficial`` (plan D8, D15).

Expected input: the public JSON download, an object with a ``Nomenclaturas`` list whose items carry
``Codigo``, ``Descricao``, ``Data_Inicio`` and ``Data_Fim`` (dates as dd/mm/yyyy). Only 8-digit
codes (full NCM items) are kept, formatted as 0000.00.00. Any other shape is rejected with a clear
message instead of being guessed (plan D26).

The download date comes from the file name (``ncm_AAAA-MM-DD.json``). Loading is an upsert by
code: rows are never deleted, so a later file only updates descriptions and validity.

Usage: ``uv run cadastro-carregar-ncm --arquivo dados/ncm/ncm_AAAA-MM-DD.json`` with
``CADASTRO_DATABASE_URL`` set.
"""

import argparse
import json
import logging
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

import psycopg

from cadastro.store.db import SCHEMA

logger = logging.getLogger(__name__)

_NOME = re.compile(r"ncm_(\d{4}-\d{2}-\d{2})\.json$", re.IGNORECASE)
_FIM_ABERTO = date(9999, 12, 31)


class ArquivoNcmInvalido(ValueError):
    """The file is not the expected Siscomex JSON."""


def _data(texto: str | None) -> date | None:
    if not texto or not texto.strip():
        return None
    try:
        return datetime.strptime(texto.strip(), "%d/%m/%Y").date()
    except ValueError as e:
        raise ArquivoNcmInvalido(f"data fora do formato dd/mm/aaaa: {texto!r}") from e


def ler_arquivo(caminho: Path) -> tuple[list[tuple[str, str | None, date | None, date | None]], date]:
    """Parse the Siscomex JSON.

    Args:
        caminho: ``ncm_AAAA-MM-DD.json``.

    Returns:
        Rows ``(codigo, descricao, inicio, fim)`` for 8-digit codes, and the download date.

    Raises:
        ArquivoNcmInvalido: Wrong file name or content shape.
    """
    nome = _NOME.search(caminho.name)
    if not nome:
        raise ArquivoNcmInvalido("o nome do arquivo deve ser ncm_AAAA-MM-DD.json (data do download)")
    baixado_em = date.fromisoformat(nome.group(1))
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        raise ArquivoNcmInvalido(f"não foi possível ler o JSON: {e}") from e
    itens = dados.get("Nomenclaturas") if isinstance(dados, dict) else None
    if not isinstance(itens, list):
        raise ArquivoNcmInvalido("o JSON não tem a lista 'Nomenclaturas' do Portal Único Siscomex")
    linhas = []
    for item in itens:
        if not isinstance(item, dict) or "Codigo" not in item:
            raise ArquivoNcmInvalido("item de 'Nomenclaturas' sem o campo 'Codigo'")
        digitos = re.sub(r"\D", "", str(item["Codigo"]))
        if len(digitos) != 8:
            continue  # chapters, positions and sub-positions are not classifiable items
        fim = _data(item.get("Data_Fim"))
        linhas.append((
            f"{digitos[:4]}.{digitos[4:6]}.{digitos[6:]}",
            (item.get("Descricao") or "").strip() or None,
            _data(item.get("Data_Inicio")),
            None if fim == _FIM_ABERTO else fim,
        ))
    if not linhas:
        raise ArquivoNcmInvalido("nenhum código NCM de 8 dígitos no arquivo")
    return linhas, baixado_em


def carregar(caminho: Path, conninfo: str) -> int:
    """Upsert the official NCM table.

    Args:
        caminho: Siscomex JSON file.
        conninfo: PostgreSQL URL.

    Returns:
        Number of 8-digit codes loaded.
    """
    linhas, baixado_em = ler_arquivo(caminho)
    with psycopg.connect(conninfo, options=f"-c search_path={SCHEMA}") as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO ncm_oficial (codigo, descricao, inicio_vigencia, fim_vigencia, arquivo_origem, data_download) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (codigo) DO UPDATE SET descricao = EXCLUDED.descricao, "
            "inicio_vigencia = EXCLUDED.inicio_vigencia, fim_vigencia = EXCLUDED.fim_vigencia, "
            "arquivo_origem = EXCLUDED.arquivo_origem, data_download = EXCLUDED.data_download, carregado_em = now()",
            [(*linha, caminho.name, baixado_em) for linha in linhas],
        )
        conn.commit()
    logger.info("Loaded %d NCM codes from %s (downloaded %s)", len(linhas), caminho.name, baixado_em)
    return len(linhas)


async def carregar_csv(caminho: Path, uri: str) -> int:
    from cadastro.store.db import criar_pool
    linhas, baixado_em = ler_arquivo(caminho)
    pool = await criar_pool(uri)
    try:
        async with pool.connection() as conn:
            for linha in linhas:
                await conn.execute(
                    "INSERT INTO ncm_oficial (codigo, descricao, inicio_vigencia, fim_vigencia, arquivo_origem, data_download) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (codigo) DO UPDATE SET descricao=EXCLUDED.descricao, "
                    "inicio_vigencia=EXCLUDED.inicio_vigencia,fim_vigencia=EXCLUDED.fim_vigencia, "
                    "arquivo_origem=EXCLUDED.arquivo_origem,data_download=EXCLUDED.data_download,carregado_em=now()",
                    (*linha, caminho.name, baixado_em))
        return len(linhas)
    finally:
        await pool.close()


def main() -> None:
    """CLI entry point."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Carrega a tabela NCM oficial (Portal Único Siscomex).")
    parser.add_argument("--arquivo", type=Path, required=True, help="dados/ncm/ncm_AAAA-MM-DD.json")
    args = parser.parse_args()
    url = os.environ.get("CADASTRO_DATABASE_URL", "").strip()
    state = os.environ.get("CADASTRO_ESTADO_URI", "").strip()
    if not url and not state:
        logger.critical("Configure CADASTRO_DATABASE_URL (veja .env.example)")
        sys.exit(1)
    try:
        if state:
            import asyncio
            asyncio.run(carregar_csv(args.arquivo, state))
        else:
            carregar(args.arquivo, url)
    except ArquivoNcmInvalido as e:
        logger.critical("Arquivo NCM inválido: %s", e)
        sys.exit(1)
