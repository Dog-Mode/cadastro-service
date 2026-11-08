"""Real PostgreSQL and HTTP boundary with native ports; Claude responses are explicit doubles."""

import httpx
import pytest

from banco_util import inserir_material, linhas, popular_pdm
from cadastro.app import create_app
from cadastro.busca.local import BuscaLocal
from cadastro.enriquecimento.agente import EnriquecimentoLocal
from cadastro.enriquecimento.auditoria import verificar_sessao
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.orquestrador.worker import processar_pendentes
from conftest import headers
from test_api import PARAFUSO_SEM_CLASSE, _PARAFUSO_VALORES
from test_enriquecimento_local import step
from test_orquestrador import VALVULA_TEXTO, _resposta_extrai, _responder, _valvula_attrs

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope='session')]


async def submit(api, ctx, text, **kw):
    created = await api.post('/v1/pedidos', headers=headers(), json={'canal': 'PORTAL', 'texto': text, **kw})
    assert created.status_code == 202, created.text
    await processar_pendentes(ctx)
    result = await api.get('/v1/pedidos/' + created.json()['pedido_id'], headers=headers())
    assert result.status_code == 200
    return result.json()


async def test_native_flow_reuse_missing_new_service_outside_and_auth(banco, settings):
    pdm = await popular_pdm(banco)
    llm = ClienteLLMFalso(_responder(pdm, {
        VALVULA_TEXTO: _resposta_extrai(pdm, 'PDM040', _valvula_attrs(pdm)),
        PARAFUSO_SEM_CLASSE: _resposta_extrai(pdm, 'PDM001', _PARAFUSO_VALORES)}))
    attrs = {k: v for k, (v, _) in _valvula_attrs(pdm).items()}
    await inserir_material(banco, '10293847', VALVULA_TEXTO.upper(), 'PDM040', attrs)
    app = create_app(settings.model_copy(update={'cadastro_worker_ativo': False}), pool=banco, llm=llm)
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.portas.busca, BuscaLocal)
        assert isinstance(app.state.portas.enriquecimento, EnriquecimentoLocal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as api:
            assert (await api.post('/v1/pedidos', json={'canal': 'PORTAL', 'texto': 'x'})).status_code == 401
            existing = await submit(api, app.state.ctx, VALVULA_TEXTO)
            assert existing['saida'] == 'JA_EXISTE', existing
            missing = await submit(api, app.state.ctx, PARAFUSO_SEM_CLASSE)
            assert missing['saida'] == 'FALTA_INFORMACAO', missing
            assert (await submit(api, app.state.ctx, 'licença software cad 12 meses'))['saida'] == 'SERVICO'
            assert (await submit(api, app.state.ctx, 'notebook 16gb'))['saida'] == 'FORA_DO_PDM'
            async with banco.connection() as conn:
                await conn.execute("UPDATE material SET status = 'BLOQUEADO' WHERE codigo = '10293847'")
            new = await submit(api, app.state.ctx, VALVULA_TEXTO)
            assert new['saida'] == 'ITEM_NOVO', new


async def test_attachment_enrichment_is_proposed_and_audited_before_possible_duplicate(banco, settings):
    pdm = await popular_pdm(banco)
    text = 'rolamento SKF 6206-2RSH folga normal'
    quote = '6206-2RSH VEDACAO: BORRACHA AMBOS LADOS'
    extracted = _resposta_extrai(pdm, 'PDM020', {
        'REFERENCIA': ('6206-2RSH', '6206-2RSH'), 'FOLGA': ('NORMAL', 'normal')})
    extracted['fabricante'] = 'SKF'
    extracted['referencia_fabricante'] = '6206-2RSH'

    def respond(stage, message, schema):
        if stage == 'classifica':
            return {'resultado': 'PDM020', 'substantivo': None, 'familia_fora_pdm': None,
                    'justificativa': 'fixture de rolamento'}
        if stage == 'enriquece':
            return step(findings=[{'atributo': 'VEDACAO', 'valor': 'BORRACHA AMBOS LADOS',
                                  'fonte_id': 'anexo', 'trecho': quote}])
        if stage == 'extrai_json':
            return extracted
        return _responder(pdm, {text: extracted})(stage, message, schema)

    await inserir_material(banco, '4001', text.upper(), 'PDM020',
        {'REFERENCIA': '6206-2RSH', 'FOLGA': 'NORMAL', 'VEDACAO': 'BORRACHA AMBOS LADOS'},
        fabricante='SKF', referencia='6206-2RSH')
    config = settings.model_copy(update={'cadastro_worker_ativo': False, 'cadastro_llm_model_enriquece': 'fake'})
    app = create_app(config, pool=banco, llm=ClienteLLMFalso(respond))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as api:
            result = await submit(api, app.state.ctx, text,
                                  anexo={'tipo': 'FICHA TECNICA', 'conteudo': quote})
    assert result['saida'] == 'POSSIVEL_DUPLICATA', result
    values = result['decisao']['especificacao']['atributos']
    enriched = next(a for a in values if a['atributo'] == 'VEDACAO')
    assert enriched['estado'] == 'proposto_aguardando_validacao'
    assert enriched['evidencias'][0]['fonte']['tipo'] == 'ANEXO'
    audit = await linhas(banco, "SELECT saida FROM execucao_etapa WHERE etapa = 'fontes_enriquecimento'")
    assert audit[0]['saida']['resultados'][0]['status'] == 'ACEITO'
    session = audit[0]['saida']['auditoria']
    assert session['status'] == 'concluido'
    assert verificar_sessao(session['auditoria'])['valido']


async def test_native_incomplete_search_cannot_confirm_existing(banco, settings):
    pdm = await popular_pdm(banco)
    await inserir_material(banco, 'A', VALVULA_TEXTO.upper(), 'PDM040',
                          {k: v for k, (v, _) in _valvula_attrs(pdm).items()})
    app = create_app(settings.model_copy(update={'cadastro_worker_ativo': False, 'cadastro_busca_backend': 'neural'}),
        pool=banco, llm=ClienteLLMFalso(_responder(pdm, {
            VALVULA_TEXTO: _resposta_extrai(pdm, 'PDM040', _valvula_attrs(pdm))})))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as api:
            result = await submit(api, app.state.ctx, VALVULA_TEXTO)
    assert result['saida'] == 'POSSIVEL_DUPLICATA', result
