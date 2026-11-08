"""Native retrieval guardrails, independent of paid models and synthetic benchmark scores."""

from copy import deepcopy

import pytest

from cadastro.busca.local import BuscaLocal
from cadastro.dominio.especificacao import Especificacao, Valor
from cadastro.portas.modelos import RequisicaoBusca, RequisicaoExemplos


class Repository:
    s3 = None

    def __init__(self, rows=(), requests=(), attachment=None):
        self.rows, self.requests, self.attachment = list(rows), list(requests), attachment

    async def materiais(self):
        return deepcopy(self.rows)

    async def pedidos_abertos(self):
        return deepcopy(self.requests)

    async def anexo(self, _id):
        return self.attachment


def material(code, ref='6206-2RSH', manufacturer='SKF', family='PDM020', **kw):
    return {'codigo': code, 'descricao_longa': f'ROLAMENTO {manufacturer} {ref}',
            'fabricante': manufacturer, 'referencia_fabricante': ref, 'id_pdm': family,
            'status': 'ATIVO', 'atributos': {}, 'evidencias': {}, **kw}


def request(text='ROLAMENTO SKF 6206-2RSH', **kw):
    spec = Especificacao(pedido_id='P', caminho='NORMAL', id_pdm='PDM020', texto_original=text,
        texto_normalizado=text, fabricante=Valor(normalizado='SKF'),
        referencia_fabricante=Valor(normalizado='6206-2RSH'))
    return RequisicaoBusca(especificacao=spec, **kw)


async def test_reference_manufacturer_and_suffix_are_not_interchangeable():
    search = BuscaLocal(Repository([material('exact'), material('suffix', ref='6206-2Z'),
                                   material('brand', manufacturer='NSK')]))
    result = await search.similares(request())
    assert result.busca_completa
    assert result.modos_executados == ['EXATA', 'PALAVRAS_CHAVE', 'SEMANTICA']
    assert result.candidatos[0].chave == 'exact'
    assert 'EXATA_REFERENCIA' in result.candidatos[0].tipos_match
    assert all('EXATA_REFERENCIA' not in c.tipos_match for c in result.candidatos[1:])


async def test_refresh_includes_new_material_without_waiting_for_batch():
    repository = Repository([material('A', ref='6206-2Z')])
    search = BuscaLocal(repository)
    first = await search.similares(request())
    repository.rows.append(material('B'))
    second = await search.similares(request())
    assert second.versao_indice != first.versao_indice
    assert second.candidatos[0].chave == 'B'


async def test_semantic_outage_does_not_fall_back_or_claim_complete():
    def failed(_docs):
        raise RuntimeError('unavailable')

    result = await BuscaLocal(Repository([material('A')]), failed).similares(request())
    assert not result.busca_completa
    assert 'SEMANTICA' not in result.modos_executados
    assert result.candidatos[0].chave == 'A'


async def test_repository_outage_and_candidate_limit_are_incomplete():
    repository = Repository([material('A'), material('B')])
    assert not (await BuscaLocal(repository).similares(request(limite=1))).busca_completa

    async def fail():
        raise OSError('no database')

    repository.materiais = fail
    assert not (await BuscaLocal(repository).similares(request())).busca_completa


async def test_example_requires_evidence_same_family_and_honors_holdout():
    def reviewed(code, family='PDM020'):
        return material(code, family=family,
            atributos={'FOLGA': {'estado': 'confirmado', 'valor_normalizado': 'NORMAL'}},
            evidencias={'FOLGA': [{'valor': 'NORMAL'}]})

    repository = Repository([reviewed('ok'), reviewed('holdout'), reviewed('other', 'PDM001'), material('legacy')])
    examples = await BuscaLocal(repository).exemplos(RequisicaoExemplos(
        id_pdm='PDM020', texto_normalizado='ROLAMENTO', excluir_chaves=['holdout']))
    assert [e.codigo for e in examples] == ['ok']


async def test_open_outside_pdm_requests_are_searchable_without_returning_self():
    repository = Repository([], [{'id': 'P', 'texto_original': 'NOTEBOOK 16GB'},
                                 {'id': 'repeat', 'texto_original': 'NOTEBOOK 16GB'}])
    req = request('NOTEBOOK 16GB', escopo=['BASE', 'PEDIDOS_ABERTOS'])
    req.especificacao.caminho, req.especificacao.id_pdm = 'FORA_DO_PDM', None
    result = await BuscaLocal(repository).similares(req)
    assert result.busca_completa
    assert [c.chave for c in result.candidatos] == ['repeat']


async def test_empty_repository_is_a_completed_zero_result_search():
    result = await BuscaLocal(Repository()).similares(request())
    assert result.busca_completa and result.candidatos == []
