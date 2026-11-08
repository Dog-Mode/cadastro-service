"""Exact, BM25 and semantic retrieval using Rag-Tools; no identity decisions."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable

from cadastro_rag.retrieval import Retriever

from cadastro.normaliza.texto import normalize_reference, normalize_text
from cadastro.portas.modelos import (
    CandidatoBusca, Exemplo, RequisicaoBusca, RequisicaoExemplos, RespostaBusca,
)

logger = logging.getLogger(__name__)


def referencia(value: str | None) -> str:
    """Only trim and uppercase; suffixes, slash and leading zeros are significant."""
    return normalize_reference(value)[0] or ''


def texto_material(m: dict) -> str:
    return ' ; '.join(str(v) for v in [
        m.get('descricao_longa'), m.get('fabricante'), m.get('referencia_fabricante'),
        *[a.get('valor_normalizado') for a in m.get('atributos', {}).values()],
    ] if v)


class BuscaLocal:
    """Content-addressed indexes refreshed from owned data; expensive work stays off-loop."""

    def __init__(self, repository, semantic_factory: Callable | None = None, timeout: float = 30):
        self.repository = repository
        self.semantic_factory = semantic_factory or (lambda docs: Retriever(docs, backend='lsa', lazy=True))
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._fingerprint = ''
        self._lexical = None
        self._semantic = None

    async def _rank(self, rows: list[dict], query: str, limit: int):
        docs = [{'id': m['codigo'], 'text': texto_material(m), 'metadata': {}} for m in rows]
        fingerprint = hashlib.sha256(json.dumps(docs, sort_keys=True).encode()).hexdigest()
        async with self._lock:
            if fingerprint != self._fingerprint:
                self._lexical = await asyncio.to_thread(Retriever, docs, lazy=True)
                self._semantic = None
                self._fingerprint = fingerprint
            rankings, modes, complete = {}, [], True
            for mode, contract in [('textual', 'PALAVRAS_CHAVE'), ('semantic', 'SEMANTICA')]:
                try:
                    if mode == 'semantic' and self._semantic is None:
                        self._semantic = await asyncio.to_thread(self.semantic_factory, docs)
                    index = self._lexical if mode == 'textual' else self._semantic
                    hits = await asyncio.to_thread(index.search, query, mode=mode, k=limit)
                    rankings[contract] = [h for h in hits if h['score'] > 0]
                    modes.append(contract)
                except Exception as exc:
                    logger.warning('Retrieval mode %s failed: %s', mode, type(exc).__name__)
                    complete = False
            return rankings, modes, complete, fingerprint

    async def similares(self, req: RequisicaoBusca, traceparent: str | None = None) -> RespostaBusca:
        """Retrieve candidates, reporting all mode failures and stable rank-fusion scores."""
        try:
            async with asyncio.timeout(self.timeout):
                return await self._similares(req)
        except Exception as exc:
            logger.warning('Search incomplete: %s trace=%s', type(exc).__name__, traceparent)
            return RespostaBusca(busca_completa=False)

    async def _similares(self, req: RequisicaoBusca) -> RespostaBusca:
        spec = req.especificacao
        rows = await self.repository.materiais() if 'BASE' in req.escopo else []
        # Keep same-family and cross-family exact-reference candidates. Unknown family stays visible.
        manufacturer = referencia(spec.fabricante.normalizado if spec.fabricante else spec.valor('FABRICANTE'))
        ref = referencia((spec.referencia_fabricante.normalizado if spec.referencia_fabricante else None)
                         or spec.valor('REFERENCIA FABRICANTE') or spec.valor('REFERENCIA'))
        excluded = set(req.excluir_chaves)
        rows = [m for m in rows if m['codigo'] not in excluded and m['status'] in req.status_material
                and (not spec.id_pdm or m.get('id_pdm') in (None, spec.id_pdm)
                     or (ref and referencia(m.get('referencia_fabricante')) == ref))]
        ranked: dict[tuple[str, str], dict] = {}

        def add(kind, key, match, score, snippet):
            item = ranked.setdefault((kind, key), {'tipo_registro': kind, 'chave': key,
                'score': 0.0, 'tipos_match': [], 'trecho': snippet})
            item['score'] += score
            if match not in item['tipos_match']:
                item['tipos_match'].append(match)

        for m in rows:
            exact = bool(manufacturer and ref and referencia(m.get('fabricante')) == manufacturer
                         and referencia(m.get('referencia_fabricante')) == ref)
            same_text = normalize_text(m.get('descricao_longa'))[0] == spec.texto_normalizado
            if exact or same_text:
                add('MATERIAL', m['codigo'], 'EXATA_REFERENCIA' if exact else 'EXATA_TEXTO',
                    1.0, m.get('descricao_longa'))
        query = ' '.join(v for v in [spec.texto_normalizado, manufacturer, ref] if v)
        modes, complete, fingerprint = ['EXATA'], True, 'empty'
        if rows:
            rankings, executed, complete, fingerprint = await self._rank(rows, query, max(req.limite, 50))
            modes.extend(executed)
            for match, hits in rankings.items():
                for rank, hit in enumerate(hits, 1):
                    add('MATERIAL', hit['id'], match, 1 / (60 + rank), hit['text'])
        else:
            modes.extend(['PALAVRAS_CHAVE', 'SEMANTICA'])
        if 'PEDIDOS_ABERTOS' in req.escopo:
            requests = await self.repository.pedidos_abertos()
            for p in requests:
                if p['id'] in excluded or p['id'] == spec.pedido_id:
                    continue
                text = normalize_text(p['texto_original'])[0] or ''
                if text == spec.texto_normalizado:
                    add('PEDIDO', p['id'], 'EXATA_TEXTO', 1.0, p['texto_original'])
            if requests:
                docs = [{'id': p['id'], 'text': p['texto_original'], 'metadata': {}}
                        for p in requests if p['id'] not in excluded and p['id'] != spec.pedido_id]
                try:
                    for mode, match in [('textual', 'PALAVRAS_CHAVE'), ('semantic', 'SEMANTICA')]:
                        index = await asyncio.to_thread(Retriever, docs, lazy=True) if mode == 'textual' else await asyncio.to_thread(self.semantic_factory, docs)
                        for rank, hit in enumerate(await asyncio.to_thread(index.search, query, mode=mode, k=req.limite), 1):
                            if hit['score'] > 0:
                                add('PEDIDO', hit['id'], match, 1 / (60 + rank), hit['text'])
                except Exception as exc:
                    logger.warning('Open-request retrieval failed: %s', type(exc).__name__)
                    complete = False
        output = sorted(ranked.values(), key=lambda c: (-c['score'], c['tipo_registro'], c['chave']))
        return RespostaBusca(busca_completa=complete and len(output) <= req.limite, modos_executados=modes,
            versao_indice=fingerprint, candidatos=[CandidatoBusca(**(c | {'score': min(1, c['score'])}))
                                                 for c in output[:req.limite]])

    async def exemplos(self, req: RequisicaoExemplos, traceparent: str | None = None) -> list[Exemplo]:
        """Only active same-family evidence-backed examples; no evaluation keys."""
        try:
            async with asyncio.timeout(self.timeout):
                rows = [m for m in await self.repository.materiais()
                        if m['status'] == 'ATIVO' and m.get('id_pdm') == req.id_pdm
                        and m['codigo'] not in req.excluir_chaves and m.get('atributos')
                        and any(a.get('valor_normalizado') for a in m['atributos'].values())
                        and all(a.get('estado') == 'confirmado' and
                                any(e.get('valor') == a.get('valor_normalizado')
                                    for e in m.get('evidencias', {}).get(name, []))
                                for name, a in m['atributos'].items() if a.get('valor_normalizado'))]
                if not rows:
                    return []
                docs = [{'id': m['codigo'], 'text': texto_material(m), 'metadata': {}} for m in rows]
                index = await asyncio.to_thread(Retriever, docs, lazy=True)
                hits = await asyncio.to_thread(index.search, req.texto_normalizado, mode='textual', k=req.limite)
                by_code = {m['codigo']: m for m in rows}
                return [Exemplo(codigo=h['id'], descricao_padrao=by_code[h['id']]['descricao_longa'])
                        for h in hits if h['score'] > 0]
        except Exception as exc:
            logger.warning('Examples unavailable: %s trace=%s', type(exc).__name__, traceparent)
            return []
