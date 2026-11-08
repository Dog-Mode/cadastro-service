"""Durability before actions, saneamento-compatible integrity and task-isolated sessions."""

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadastro.enriquecimento.auditoria import (
    ArquivosAuditoria, Auditoria, FalhaAuditoria, verificar_sessao,
)
from cadastro.enriquecimento.agente import EnriquecimentoLocal
from cadastro.llm.cliente import ClienteAnthropic
from test_busca_local import Repository
from test_enriquecimento_local import Sources, agent, finding, pdm, real_row, req, step


async def test_events_and_summary_match_and_detect_tampering(tmp_path):
    tool, _ = agent(Repository([real_row()]), Sources(),
                    [step('consultar', source='catalog'), step(findings=[finding()])])
    tool.audit_factory = lambda: Auditoria(str(tmp_path))
    await tool.enriquecer(req(), 'trace-1')
    reference = tool.auditoria_ultima()
    path = Path(reference['auditoria'])
    checked = verificar_sessao(str(path))
    assert checked['valido'] and checked['status'] == 'concluido'
    lines = (path / 'eventos.jsonl').read_text(encoding='utf-8').splitlines()
    events = [json.loads(line) for line in lines]
    types = [e['tipo'] for e in events]
    assert types[0] == 'inicio' and types[-1] == 'fim'
    assert {'chamada', 'ferramenta', 'chamada_modelo', 'modelo', 'verificacao_automatica'} <= set(types)
    calls = [i for i, e in enumerate(events) if e['tipo'] == 'chamada']
    for position in calls:
        assert any(e['tipo'] == 'ferramenta' and e['ferramenta'] == events[position]['ferramenta']
                   for e in events[position + 1:])
    previous = '0' * 64
    for index, event in enumerate(events, 1):
        digest = event.pop('hash')
        canonical = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        previous = hashlib.sha256((previous + canonical).encode()).hexdigest()
        assert event['seq'] == index and digest == previous
    summary = json.loads((path / 'sessao.json').read_text(encoding='utf-8'))
    assert summary['estado_final']['tokens_entrada'] is None  # simulated LLM has no actual usage
    assert summary['estado_final']['enriquecimentos'] == 1
    (path / 'eventos.jsonl').write_text('\n'.join(lines).replace('trace-1', 'alterado'), encoding='utf-8')
    assert not verificar_sessao(str(path))['valido']


@pytest.mark.parametrize('corruption', ['missing-summary', 'truncated-events', 'summary-state'])
async def test_incomplete_or_mismatching_summary_is_invalid(tmp_path, corruption):
    audit = Auditoria(str(tmp_path))
    await audit.registrar('inicio')
    await audit.registrar('fim', status='concluido')
    await audit.finalizar(status='concluido')
    path = Path(audit.prefixo)
    if corruption == 'missing-summary':
        (path / 'sessao.json').unlink()
    elif corruption == 'truncated-events':
        (path / 'eventos.jsonl').write_text('{', encoding='utf-8')
    else:
        summary = json.loads((path / 'sessao.json').read_text(encoding='utf-8'))
        summary['estado_final']['passo'] = 99
        (path / 'sessao.json').write_text(json.dumps(summary), encoding='utf-8')
    assert not verificar_sessao(audit.prefixo)['valido']


async def test_secrets_are_redacted_in_nested_events_and_summary(tmp_path):
    key = 'local-test-secret-value'
    audit = Auditoria(str(tmp_path), secrets=(key,))
    await audit.registrar('inicio', documento={'texto': f'valor {key}', 'api_key': 'other'},
                          token='Bearer a.b.c', source='sk-ant-' + 'x' * 20)
    await audit.registrar('fim', status='concluido')
    await audit.finalizar(status='concluido', resposta=key)
    for name in ('eventos.jsonl', 'sessao.json'):
        text = (Path(audit.prefixo) / name).read_text(encoding='utf-8')
        assert key not in text and 'a.b.c' not in text and 'sk-ant-' not in text
        assert '[REDACTED]' in text
    assert verificar_sessao(audit.prefixo)['valido']


class FailingStore:
    prefixo = 'test://audit'

    def __init__(self, fail_event=1, fail_summary=False):
        self.calls, self.fail_event, self.fail_summary = 0, fail_event, fail_summary

    def write(self, name, data):
        if name == 'eventos.jsonl':
            self.calls += 1
            if self.calls == self.fail_event:
                raise OSError('do not expose storage error detail')
        elif self.fail_summary:
            raise OSError('do not expose storage error detail')


@pytest.mark.parametrize('event', [1, 2, 4])
async def test_audit_failure_before_action_never_calls_model(tmp_path, event):
    # Event 1=start, 2=attachment tool intent, 3=tool result, 4=model call intent.
    repository = Repository(attachment={'documento': 'anexo', 'conteudo': '6206-2Z DIAMETRO: 30MM'})
    tool, llm = agent(repository, answers=[step(findings=[finding(source='anexo')])])
    tool.audit_factory = lambda: Auditoria(str(tmp_path), store=FailingStore(event))
    with pytest.raises(FalhaAuditoria):
        await tool.enriquecer(req())
    assert llm.chamadas == []
    assert tool.auditoria_ultima() is None


async def test_summary_failure_prevents_returning_computed_proposals(tmp_path):
    repository = Repository(attachment={'documento': 'anexo', 'conteudo': '6206-2Z DIAMETRO: 30MM'})
    tool, llm = agent(repository, answers=[step(findings=[finding(source='anexo')])])
    tool.audit_factory = lambda: Auditoria(str(tmp_path), store=FailingStore(999, True))
    with pytest.raises(FalhaAuditoria):
        await tool.enriquecer(req())
    assert len(llm.chamadas) == 1 and tool.auditoria_ultima() is None


async def test_concurrent_requests_do_not_share_session_or_usage(tmp_path):
    tool, _ = agent()
    tool.audit_factory = lambda: Auditoria(str(tmp_path))

    async def run(pid):
        await tool.enriquecer(req(pedido_id=pid))
        return tool.auditoria_ultima()

    first, second = await asyncio.gather(run('A'), run('B'))
    assert first['sessao'] != second['sessao']
    for pid, result in zip(['A', 'B'], [first, second]):
        summary = json.loads((Path(result['auditoria']) / 'sessao.json').read_text(encoding='utf-8'))
        assert summary['pedido_id'] == pid and verificar_sessao(result['auditoria'])['valido']
    assert tool.auditoria_ultima() is None  # child task references must not leak to their parent


async def test_timeout_has_an_interrupted_verifiable_summary(tmp_path):
    tool, _ = agent()
    tool.timeout = 0.01
    tool.audit_factory = lambda: Auditoria(str(tmp_path))

    async def slow(_):
        await asyncio.sleep(1)

    tool.repository.anexo = slow
    result = await tool.enriquecer(req())
    assert result.nao_encontrados == ['DIAMETRO']
    assert verificar_sessao(tool.auditoria_ultima()['auditoria'])['status'] == 'interrompido'


async def test_real_adapter_provider_usage_is_task_local():
    client = ClienteAnthropic('fake-offline', 1)

    async def create(**kwargs):
        await asyncio.sleep(0.01 if kwargs['model'] == 'A' else 0)
        return SimpleNamespace(stop_reason='end_turn', id=kwargs['model'], usage=SimpleNamespace(
            input_tokens=10 if kwargs['model'] == 'A' else 20, output_tokens=3,
            cache_creation_input_tokens=0, cache_read_input_tokens=0))

    client._cliente.beta.messages.create = create

    async def run(model):
        await client._criar('enriquece', model=model)
        return client.metricas_ultima_chamada()

    try:
        first, second = await asyncio.gather(run('A'), run('B'))
        assert first['uso']['input_tokens'] == 10
        assert second['uso']['input_tokens'] == 20
        assert client.metricas_ultima_chamada() is None
    finally:
        await client.fechar()


class AuditS3:
    def __init__(self):
        self.objects, self.requests = {}, []

    def put_object(self, **kwargs):
        self.requests.append(kwargs)
        key = kwargs['Key']
        if 'IfNoneMatch' in kwargs:
            assert key not in self.objects
        else:
            assert kwargs['IfMatch'] == self.objects[key][1]
        etag = hashlib.md5(kwargs['Body']).hexdigest()
        self.objects[key] = (kwargs['Body'], etag)
        return {'ETag': etag}


async def test_s3_audit_only_writes_session_log_objects_with_conditions(tmp_path):
    s3 = AuditS3()
    store = ArquivosAuditoria('s3://bucket/agent_logs/enriquecimento', 'session', client=s3)
    audit = Auditoria(str(tmp_path), store=store)
    await audit.registrar('inicio')
    await audit.registrar('fim', status='concluido')
    await audit.finalizar(status='concluido')
    assert [r['Key'].rsplit('/', 1)[1] for r in s3.requests] == ['eventos.jsonl', 'eventos.jsonl', 'sessao.json']
    assert s3.requests[0]['IfNoneMatch'] == '*'
    assert 'IfMatch' in s3.requests[1]
    assert all(r['Key'].startswith('agent_logs/enriquecimento/session/') for r in s3.requests)
