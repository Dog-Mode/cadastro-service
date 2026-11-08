"""Source applicability, restricted tool use and proposed evidence, with scripted Claude."""

import json
import socket

import httpx
import pytest

from cadastro.dominio.especificacao import Fonte
from cadastro.enriquecimento.agente import EnriquecimentoLocal
from cadastro.enriquecimento.fontes import Documento, FontesExternas
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.pdm.modelo import AtributoPdm, ClassePdm, Pdm
from cadastro.portas.modelos import RequisicaoEnriquecimento
from test_busca_local import Repository, material


def req(**kw):
    return RequisicaoEnriquecimento(**({'pedido_id': 'P', 'id_pdm': 'PDM020', 'fabricante': 'NSK',
        'referencia_fabricante': '6206-2Z', 'atributos_faltantes': ['DIAMETRO'],
        'valores_permitidos': {'DIAMETRO': ['30MM', '31MM']}} | kw))


def pdm():
    cls = ClassePdm('PDM020', 'ROLAMENTO', None, 'MRO', 'PC', 'ATRIBUTOS',
        atributos=[AtributoPdm('DIAMETRO', 1, True, None, None, ('30MM', '31MM'))])
    return Pdm({cls.id_pdm: cls}, frozenset({'PC'}))


def finding(value='30MM', quote='6206-2Z DIAMETRO: 30MM', source='catalog'):
    return {'atributo': 'DIAMETRO', 'valor': value, 'fonte_id': source, 'trecho': quote}


def step(action='concluir', findings=(), source=None):
    return {'acao': action, 'fonte_id': source, 'justificativa': 'Consultar ficha da variante exata',
            'resultados': list(findings)}


class Sources(FontesExternas):
    def __init__(self, text='6206-2Z DIAMETRO: 30MM'):
        self.text = text
        self.calls = []

    def disponiveis(self, request, real):
        return [{'id': 'catalog', 'atributos': ['DIAMETRO']}] if real else []

    async def ler(self, source, ref):
        self.calls.append(source['id'])
        return Documento('catalog', self.text, Fonte(tipo='CATALOGO_FABRICANTE',
            documento='https://www.nsk.com/product/6206-2Z', dominio='www.nsk.com',
            variante_descrita=ref, versao_data='2026-11-08', localizacao='ficha tecnica'),
            ('DIAMETRO',), {})


def agent(repository=None, sources=None, answers=None, max_steps=6):
    script = iter(answers or [])
    llm = ClienteLLMFalso(lambda *_: next(script, None))
    return EnriquecimentoLocal(repository or Repository(), pdm(), llm, 'modelo-teste',
                               sources or Sources(), max_steps=max_steps), llm


def real_row():
    return material('real', ref='6206-2Z', manufacturer='NSK', registro_real=True)


async def test_verified_real_catalog_and_exact_quote():
    sources = Sources()
    tool, llm = agent(Repository([real_row()]), sources,
        [step('consultar', source='catalog'), step(findings=[finding()])])
    response = await tool.enriquecer(req())
    assert response.resultados[0].status == 'ACEITO'
    assert response.resultados[0].fonte.localizacao.endswith('linha 1')
    assert response.resultados[0].part_number_exato
    assert not response.nao_encontrados
    assert len(llm.chamadas) == 2 and sources.calls == ['catalog']


async def test_caller_cannot_claim_real_record_eligibility():
    sources = Sources()
    tool, llm = agent(Repository([material('fake', ref='6206-2Z', manufacturer='NSK')]), sources)
    response = await tool.enriquecer(req(registro_real=True))
    assert response.nao_encontrados == ['DIAMETRO']
    assert sources.calls == [] and llm.chamadas == []


@pytest.mark.parametrize('text,found', [
    ('6206-2RSH DIAMETRO: 30MM', finding(quote='6206-2RSH DIAMETRO: 30MM')),
    ('6206-2Z DIAMETRO: 30MM', finding(value='99MM')),
    ('6206-2Z DIAMETRO: 30MM', finding(quote='invented 6206-2Z DIAMETRO: 30MM')),
    ('6206-2Z DIAMETRO: 30MM', finding(source='injected-tool')),
    ('6206-2Z DIAMETRO: 130MM', finding(value='30MM', quote='6206-2Z DIAMETRO: 130MM')),
], ids=['wrong-suffix', 'outside-pdm', 'fabricated-quote', 'unknown-source', 'numeric-substring'])
async def test_model_claims_never_override_applicability(text, found):
    tool, _ = agent(Repository([real_row()]), Sources(text),
                    [step('consultar', source='catalog'), step(findings=[found])])
    result = await tool.enriquecer(req())
    assert not any(v.status == 'ACEITO' for v in result.resultados)
    assert result.nao_encontrados == ['DIAMETRO']


async def test_prompt_injection_unknown_tools_and_step_budget():
    tool, llm = agent(Repository([real_row()]), answers=[step('executar_sql', source='catalog')])
    assert (await tool.enriquecer(req())).nao_encontrados == ['DIAMETRO']
    assert len(llm.chamadas) == 1
    tool, llm = agent(Repository([real_row()]), answers=[step('consultar', source='catalog')], max_steps=1)
    assert (await tool.enriquecer(req())).nao_encontrados == ['DIAMETRO']
    assert len(llm.chamadas) == 1


async def test_attachment_takes_priority_and_remains_evidenced():
    attachment = {'documento': 'pedido:P:anexo', 'conteudo': '6206-2Z DIAMETRO: 30MM'}
    tool, llm = agent(Repository([real_row()], attachment=attachment),
                     answers=[step(findings=[finding(source='anexo')])])
    response = await tool.enriquecer(req())
    assert len(llm.chamadas) == 1
    assert response.resultados[0].fonte.tipo == 'ANEXO'


async def test_conflicting_confirmed_base_values_do_not_choose_one():
    rows = []
    for code, value in [('A', '30MM'), ('B', '31MM')]:
        rows.append(material(code, ref='6206-2Z', manufacturer='NSK',
            atributos={'DIAMETRO': {'estado': 'confirmado', 'valor_normalizado': value}},
            evidencias={'DIAMETRO': [{'valor': value, 'id': code}]}))
    tool, llm = agent(Repository(rows))
    response = await tool.enriquecer(req())
    assert len(response.resultados) == 2
    assert all(r.motivo_rejeicao == 'FONTES_CONFLITANTES' for r in response.resultados)
    assert not llm.chamadas


@pytest.mark.parametrize('url,ip', [
    ('http://www.nsk.com/product', '93.184.215.14'),
    ('https://www.nsk.com.evil.test/product', '93.184.215.14'),
    ('https://www.nsk.com/product', '127.0.0.1'),
    ('https://user:pass@www.nsk.com/product', '93.184.215.14'),
])
async def test_source_network_policy_rejects_before_request(url, ip):
    calls = []
    sources = FontesExternas('', frozenset({'nsk.com'}),
        resolver=lambda *_args, **_kw: [(socket.AF_INET, 1, 6, '', (ip, 443))],
        transport=httpx.MockTransport(lambda r: calls.append(r)))
    with pytest.raises(ValueError):
        await sources.ler({'id': 'x', 'url': url, 'tipo': 'CATALOGO_FABRICANTE', 'atributos': []}, '6206-2Z')
    assert calls == []


async def test_external_html_redirect_and_large_body_are_rejected():
    sources = FontesExternas('', frozenset({'nsk.com'}), max_bytes=80,
        resolver=lambda *_args, **_kw: [(socket.AF_INET, 1, 6, '', ('93.184.215.14', 443))],
        transport=httpx.MockTransport(lambda _: httpx.Response(307, headers={'location': 'http://127.0.0.1'})))
    config = {'id': 'x', 'url': 'https://www.nsk.com/product', 'tipo': 'CATALOGO_FABRICANTE', 'atributos': []}
    with pytest.raises(httpx.HTTPStatusError):
        await sources.ler(config, '6206-2Z')
    sources.transport = httpx.MockTransport(lambda _: httpx.Response(200, text='x' * 81,
                                                                    headers={'content-type': 'text/plain'}))
    with pytest.raises(ValueError):
        await sources.ler(config, '6206-2Z')


async def test_html_table_extraction_and_dns_pin_preserve_the_verified_host():
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, text='<script>6206-2Z DIAMETRO: 99MM</script>'
            '<table><tr><td>6206-2Z</td><td>DIAMETRO: 30MM</td></tr></table>',
            headers={'content-type': 'text/html'})

    sources = FontesExternas('', frozenset({'nsk.com'}),
        resolver=lambda *_args, **_kw: [(socket.AF_INET, 1, 6, '', ('93.184.215.14', 443))],
        transport=httpx.MockTransport(respond))
    doc = await sources.ler({'id': 'catalog', 'url': 'https://www.nsk.com/product',
        'tipo': 'CATALOGO_FABRICANTE', 'atributos': ['DIAMETRO'], 'versao_data': '2026-11-08'}, '6206-2Z')
    assert doc.texto == '6206-2Z DIAMETRO: 30MM'
    assert calls[0].url.host == '93.184.215.14'
    assert calls[0].headers['host'] == 'www.nsk.com'
    assert calls[0].extensions['sni_hostname'] == 'www.nsk.com'
    assert doc.fonte.documento == 'https://www.nsk.com/product'


def test_standard_policy_does_not_fill_strength_and_works_for_fictitious_reference(tmp_path):
    policy = {'fontes': [{'id': 'standard', 'id_pdm': 'PDM001', 'tipo': 'NORMA',
        'referencias': ['DIN 933'], 'atributos': ['ROSCA'],
        'url': 'https://www.nsk.com/approved-standard', 'versao_data': 'test-source'}]}
    path = tmp_path / 'sources.json'
    path.write_text(json.dumps(policy), encoding='utf-8')
    sources = FontesExternas(str(path), frozenset({'nsk.com'}))
    request = req(id_pdm='PDM001', fabricante=None, referencia_fabricante='DIN 933', atributos_faltantes=['ROSCA'])
    assert sources.disponiveis(request, False)[0]['id'] == 'standard'
    sources.config['fontes'][0]['atributos'] = ['CLASSE RESISTENCIA']
    assert sources.disponiveis(request.model_copy(update={'atributos_faltantes': ['CLASSE RESISTENCIA']}), False) == []
