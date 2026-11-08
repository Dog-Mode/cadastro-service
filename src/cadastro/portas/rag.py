"""Rag-Tools BM25/LSA/RRF over Cadastro-owned records; ranking never proves identity."""
import asyncio
import hashlib
import json
from collections import OrderedDict
from threading import Lock

from cadastro_rag.retrieval import Retriever

from cadastro.portas.modelos import CandidatoBusca, Exemplo
from cadastro.portas.stub import StubBusca


class RagBusca(StubBusca):
    def __init__(self, pool):
        super().__init__(pool)
        self._indices = OrderedDict()
        self._lock = Lock()

    def _search(self, rows, query, limit):
        documents = [{"id": row["codigo"], "text": row["descricao_longa"] or ""} for row in rows]
        digest = hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()
        with self._lock:
            if digest not in self._indices:
                self._indices[digest] = Retriever(documents, backend="lsa", dimensions=32, lazy=True)
                if len(self._indices) > 8:
                    self._indices.popitem(last=False)
            return self._indices[digest].search(query, mode="hybrid", k=limit)

    async def _materiais(self, conn, req, consulta, ref):
        exact = await super()._materiais(conn, req, consulta, ref)
        if not req.especificacao.id_pdm:
            return exact
        rows = await (await conn.execute(
            "SELECT codigo, descricao_longa FROM material WHERE id_pdm = ? "
            "AND status IN (SELECT value FROM json_each(?)) "
            "AND NOT (codigo IN (SELECT value FROM json_each(?))) ORDER BY codigo LIMIT 5001",
            (req.especificacao.id_pdm, req.status_material, req.excluir_chaves))).fetchall()
        if len(rows) > 5000:
            raise ValueError("RAG family exceeds bounded index")
        hits = await asyncio.to_thread(self._search, rows, req.especificacao.texto_normalizado, req.limite)
        found = {candidate.chave: candidate for candidate in exact}
        for hit in hits:
            if hit["id"] in found:
                continue
            parts = hit["components"]
            lexical = parts.get("textual", {}).get("score", 0)
            semantic = parts.get("semantic", {}).get("score", 0)
            if lexical <= 0 and semantic < 0.2:
                continue
            found[hit["id"]] = CandidatoBusca(tipo_registro="MATERIAL", chave=hit["id"],
                score=min(0.99, max(0, hit["score"] * 30)), tipos_match=["PALAVRAS_CHAVE", "SEMANTICA"], trecho=hit["text"])
        return list(found.values())

    async def similares(self, req, traceparent=None):
        result = await super().similares(req, traceparent)
        if result.busca_completa:
            result.modos_executados = ["EXATA", "PALAVRAS_CHAVE", "SEMANTICA"]
            result.versao_indice = "rag-tools-bm25-lsa-rrf-v1"
        return result

    async def exemplos(self, req, traceparent=None):
        async with self._pool.connection() as conn:
            rows = await (await conn.execute("SELECT codigo, descricao_longa FROM material WHERE id_pdm = ? AND status = 'ATIVO' AND descricao_longa IS NOT NULL AND NOT (codigo IN (SELECT value FROM json_each(?))) ORDER BY codigo LIMIT 5001", (req.id_pdm, req.excluir_chaves))).fetchall()
        if len(rows) > 5000:
            raise ValueError("RAG family exceeds bounded index")
        hits = await asyncio.to_thread(self._search, rows, req.texto_normalizado, req.limite)
        return [Exemplo(codigo=hit["id"], descricao_padrao=hit["text"]) for hit in hits]
