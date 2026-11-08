"""One paid Claude extraction over an illustrative attachment; no material or catalog writes."""

import argparse
import asyncio
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import sys

from cadastro.enriquecimento.agente import EnriquecimentoLocal
from cadastro.enriquecimento.auditoria import verificar_sessao
from cadastro.enriquecimento.fontes import FontesExternas
from cadastro.llm.cliente import ClienteAnthropic
from cadastro.pdm.modelo import Pdm
from cadastro.portas.modelos import RequisicaoEnriquecimento

logger = logging.getLogger(__name__)


class AnexoIlustrativo:
    """Only a local illustrative attachment, never a manufacturer catalog claim."""

    async def anexo(self, _):
        return {'documento': 'anexo ilustrativo do teste de auditoria',
                'conteudo': 'DEMO-AUDITORIA-001 VEDACAO: BORRACHA AMBOS LADOS',
                'versao_data': datetime.now(UTC).isoformat()}

    async def materiais(self):
        return []


async def executar(model: str, destination: str):
    key = os.environ.get('ANTHROPIC_API_KEY')
    if not key:
        raise RuntimeError('Configure ANTHROPIC_API_KEY no ambiente da execucao')
    fixture = Path(__file__).resolve().parents[1] / 'tests' / 'fixtures' / 'pdm_amostra.json'
    data = json.loads(fixture.read_text(encoding='utf-8'))
    pdm = Pdm.de_linhas(data['classes'], data['atributos'], data['ncm'], data['unidades'], data['substantivos'])
    llm = ClienteAnthropic(key, timeout_s=45, limite_chamadas=1, max_retries=0)
    try:
        agent = EnriquecimentoLocal(AnexoIlustrativo(), pdm, llm, model,
            FontesExternas('', frozenset()), timeout=60, max_steps=1,
            audit_path=destination, secrets=(key,))
        result = await agent.enriquecer(RequisicaoEnriquecimento(pedido_id='DEMO-AUDITORIA',
            id_pdm='PDM020', referencia_fabricante='DEMO-AUDITORIA-001',
            atributos_faltantes=['VEDACAO'], valores_permitidos={'VEDACAO':
                list(pdm.classe('PDM020').atributo('VEDACAO').valores_permitidos)}),
            traceparent='00-' + 'a' * 32 + '-' + 'b' * 16 + '-01')
        reference = agent.auditoria_ultima()
        assert reference is not None, 'A sessao deve ter auditoria persistida'
        verification = verificar_sessao(reference['auditoria'])
        assert verification['valido'], verification
        assert llm.chamadas == 1, 'O teste deve executar uma unica chamada paga, sem retries'
        assert any(r.atributo == 'VEDACAO' and r.valor == 'BORRACHA AMBOS LADOS'
                   and r.status == 'ACEITO' for r in result.resultados), 'O atributo ilustrativo nao foi recuperado'
        metrics = llm.metricas_ultima_chamada()
        assert metrics and metrics.get('uso'), 'O uso deve vir da resposta real do provedor'
        if not destination.startswith('s3://'):
            for name in ('eventos.jsonl', 'sessao.json'):
                assert key not in (Path(reference['auditoria']) / name).read_text(encoding='utf-8')
        logger.info('Claude real e auditoria verificados: %s', json.dumps({
            **reference, 'verificacao': verification, 'propostas': len(result.resultados),
            'modelo': model, 'uso': metrics['uso'], 'dados': 'anexo ilustrativo; nenhum material gravado'}))
    finally:
        await llm.fechar()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--modelo', default=os.environ.get('CADASTRO_LLM_MODEL_ENRIQUECE')
                        or os.environ.get('CADASTRO_LLM_MODEL_EXTRAI'))
    parser.add_argument('--auditoria', default='logs/enriquecimento')
    args = parser.parse_args()
    if not args.modelo:
        parser.error('Informe --modelo com um ID disponivel na sua conta')
    logging.basicConfig(level=logging.INFO)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    try:
        asyncio.run(executar(args.modelo, args.auditoria))
    except Exception as exc:
        logger.error('Verificacao nao concluida: %s', type(exc).__name__)
        sys.exit(1)
