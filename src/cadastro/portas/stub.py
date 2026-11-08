"""Local stand-in for the worker-service, used while ``BUSCA_SERVICE_URL`` is empty.

Same interface as the HTTP client. It runs only the exact and keyword modes over this service's own
tables (no semantic index), so it reports ``modos_executados`` without ``SEMANTICA``. Enrichment
finds nothing: external sources are the worker-service's job.
"""

import logging
import re

from cadastro.store.snapshot import SnapshotStore as AsyncConnectionPool

from cadastro.normaliza.classe import search_text
from cadastro.normaliza.texto import normalize_text
from cadastro.portas.modelos import (
    CandidatoBusca,
    Exemplo,
    RequisicaoBusca,
    RequisicaoEnriquecimento,
    RequisicaoExemplos,
    RespostaBusca,
    RespostaEnriquecimento,
)

logger = logging.getLogger(__name__)

# Words of request phrasing that say nothing about the item.
_PALAVRAS_VAZIAS = frozenset(
    "A AS O OS DE DA DO DAS DOS E EM PARA PRA PRO COM POR UM UMA FAVOR PRECISO PRECISAMOS CADASTRAR "
    "CADASTRO SOLICITO SEGUE ITEM NOVO BOM DIA PECA PECAS NA NO NOS".split()
)
_SCORE_MINIMO = 0.3
_PREFILTRO_MAX = 5000


def _tokens(texto: str) -> set[str]:
    return {t for t in re.split(r"[\s;:]+", search_text(texto)) if t and t not in _PALAVRAS_VAZIAS}


def _score(consulta: set[str], alvo: set[str]) -> float:
    return len(consulta & alvo) / len(consulta) if consulta else 0.0


class StubBusca:
    """Exact + keyword search over the ``material`` and ``pedido`` tables of this service."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        """Bind the stub to this service's pool.

        Args:
            pool: The service's own pool.
        """
        self._pool = pool

    async def similares(self, req: RequisicaoBusca, traceparent: str | None = None) -> RespostaBusca:
        """Exact reference/text match and keyword overlap; never semantic."""
        spec = req.especificacao
        partes = [spec.substantivo or "", spec.texto_normalizado]
        partes += [a.valor_normalizado or "" for a in spec.atributos if a.tem_valor]
        consulta = _tokens(" ".join(partes))
        ref = spec.referencia_fabricante.normalizado if spec.referencia_fabricante else None
        if not ref:
            ref = next((spec.valor(n) for n in ("REFERENCIA", "REFERENCIA FABRICANTE") if spec.valor(n)), None)
        candidatos: list[CandidatoBusca] = []
        try:
            async with self._pool.connection() as conn:
                if "BASE" in req.escopo:
                    candidatos += await self._materiais(conn, req, consulta, ref)
                if "PEDIDOS_ABERTOS" in req.escopo:
                    candidatos += await self._pedidos(conn, req, consulta)
        except Exception as e:  # noqa: BLE001 - degrade like the real client would
            logger.error("Stub search failed: %s", e)
            return RespostaBusca(busca_completa=False)
        candidatos.sort(key=lambda c: c.score, reverse=True)
        return RespostaBusca(
            busca_completa=True,
            candidatos=candidatos[: req.limite],
            modos_executados=["EXATA", "PALAVRAS_CHAVE"],
            versao_indice="stub-local",
        )

    async def _materiais(self, conn, req: RequisicaoBusca, consulta: set[str], ref: str | None) -> list[CandidatoBusca]:
        spec = req.especificacao
        filtros, params = ["status IN (SELECT value FROM json_each(?))", "NOT (codigo IN (SELECT value FROM json_each(?)))"], [req.status_material, req.excluir_chaves]
        if spec.id_pdm:
            filtros.append("(id_pdm = ? OR referencia_fabricante = ?)")
            params += [spec.id_pdm, ref]
        elif spec.familia_fora_pdm:
            filtros.append("texto_busca LIKE ?")
            params.append(f"{spec.familia_fora_pdm}%")
        else:
            return []
        cur = await conn.execute(
            f"SELECT codigo, texto_busca, descricao_longa, referencia_fabricante FROM material "
            f"WHERE {' AND '.join(filtros)} LIMIT {_PREFILTRO_MAX}",
            params,
        )
        saida = []
        for r in await cur.fetchall():
            tipos, score = [], _score(consulta, _tokens(r["texto_busca"] or ""))
            texto = f" {r['texto_busca'] or ''} "
            if ref and (r["referencia_fabricante"] == ref or f" {ref} " in texto):
                tipos.append("EXATA_REFERENCIA")
                score = 1.0
            elif score >= _SCORE_MINIMO:
                tipos.append("PALAVRAS_CHAVE")
            if tipos:
                saida.append(CandidatoBusca(
                    tipo_registro="MATERIAL", chave=r["codigo"], score=round(score, 3),
                    tipos_match=tipos, trecho=r["descricao_longa"],
                ))
        return saida

    async def _pedidos(self, conn, req: RequisicaoBusca, consulta: set[str]) -> list[CandidatoBusca]:
        spec = req.especificacao
        cur = await conn.execute(
            "SELECT id, texto_original FROM pedido WHERE caminho = 'FORA_DO_PDM' "
            "AND status = 'NA_FILA_CADASTRISTA' AND id <> ? AND NOT (id IN (SELECT value FROM json_each(?)))",
            (spec.pedido_id, req.excluir_chaves),
        )
        saida = []
        for r in await cur.fetchall():
            texto = normalize_text(r["texto_original"])[0] or ""
            if texto == spec.texto_normalizado:
                saida.append(CandidatoBusca(tipo_registro="PEDIDO", chave=r["id"], score=1.0,
                                            tipos_match=["EXATA_TEXTO"], trecho=r["texto_original"]))
                continue
            score = _score(consulta, _tokens(texto))
            if score >= _SCORE_MINIMO:
                saida.append(CandidatoBusca(tipo_registro="PEDIDO", chave=r["id"], score=round(score, 3),
                                            tipos_match=["PALAVRAS_CHAVE"], trecho=r["texto_original"]))
        return saida

    async def exemplos(self, req: RequisicaoExemplos, traceparent: str | None = None) -> list[Exemplo]:
        """Active materials of the same class, excluding the reserved evaluation keys."""
        try:
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT codigo, descricao_longa FROM material WHERE id_pdm = ? AND status = 'ATIVO' "
                    "AND NOT (codigo IN (SELECT value FROM json_each(?))) AND descricao_longa IS NOT NULL ORDER BY codigo LIMIT ?",
                    (req.id_pdm, req.excluir_chaves, req.limite),
                )
                return [Exemplo(codigo=r["codigo"], descricao_padrao=r["descricao_longa"]) for r in await cur.fetchall()]
        except Exception as e:  # noqa: BLE001 - examples are optional
            logger.error("Stub examples failed: %s", e)
            return []


class StubEnriquecimento:
    """Finds nothing: external enrichment belongs to the worker-service."""

    async def enriquecer(
        self, req: RequisicaoEnriquecimento, traceparent: str | None = None
    ) -> RespostaEnriquecimento:
        """Report every requested attribute as not found."""
        logger.info("Stub enrichment: %d attributes not searched", len(req.atributos_faltantes))
        return RespostaEnriquecimento(nao_encontrados=list(req.atributos_faltantes))
