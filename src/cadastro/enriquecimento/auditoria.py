"""Session audit compatible with saneamento's JSONL hash chain and summary format."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import argparse
import logging
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from datetime import UTC, datetime

GENESIS = '0' * 64


class FalhaAuditoria(RuntimeError):
    """No investigation may act or return proposals without a durable audit."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec='milliseconds')


def chain(previous: str, body: dict) -> tuple[str, str]:
    """Match saneamento's canonical SHA256(previous hash + event JSON) exactly."""
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    digest = hashlib.sha256((previous + canonical).encode()).hexdigest()
    return json.dumps({**body, 'hash': digest}, ensure_ascii=False, separators=(',', ':')), digest


class ArquivosAuditoria:
    """Exclusive new session, atomic local replacement or conditional S3 replacement."""

    def __init__(self, destino: str, sessao: str, client=None):
        self.prefixo = destino.rstrip('/\\') + '/' + sessao
        self.client = client
        self.etags: dict[str, str] = {}
        self.s3 = self.prefixo.startswith('s3://')
        if self.s3:
            parsed = urlsplit(self.prefixo)
            if not parsed.netloc or not parsed.path.strip('/') or parsed.query or parsed.fragment:
                raise ValueError('Invalid audit S3 prefix')
            self.bucket, self.key = parsed.netloc, parsed.path.strip('/')
            if client is None:
                import boto3
                from botocore.config import Config

                self.client = boto3.client('s3', config=Config(connect_timeout=3, read_timeout=5,
                    retries={'max_attempts': 1}))
        else:
            Path(self.prefixo).mkdir(parents=True, exist_ok=False, mode=0o700)

    def write(self, nome: str, data: bytes) -> None:
        if self.s3:
            condition = {'IfMatch': self.etags[nome]} if nome in self.etags else {'IfNoneMatch': '*'}
            result = self.client.put_object(Bucket=self.bucket, Key=self.key + '/' + nome,
                Body=data, ContentType='application/json' if nome.endswith('.json') else 'application/x-ndjson',
                **condition)
            self.etags[nome] = result['ETag']
            return
        target = Path(self.prefixo) / nome
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.prefixo, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def read(self, nome: str) -> bytes:
        if not self.s3:
            return (Path(self.prefixo) / nome).read_bytes()
        response = self.client.get_object(Bucket=self.bucket, Key=self.key + '/' + nome)
        body = response['Body']
        try:
            return body.read(2 * 1024 * 1024)
        finally:
            body.close()


class Auditoria:
    """Persist every event before its action. Never retain secrets in event payloads."""

    def __init__(self, destino: str, *, secrets=(), store=None):
        self.sessao = f'{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:6]}'
        self.store = store or ArquivosAuditoria(destino, self.sessao)
        self.prefixo = self.store.prefixo
        self.linhas: list[str] = []
        self.hash = GENESIS
        self.secrets = tuple(value for value in secrets if value)
        self.estado = {'passo': 0, 'chamadas': 0, 'erros_seguidos': 0, 'bloqueios': 0,
                       'enriquecimentos': 0, 'tokens_entrada': 0, 'tokens_saida': 0,
                       'tokens_cache_criacao': 0, 'tokens_cache_leitura': 0}
        self._lock = asyncio.Lock()
        self.status = 'concluido'

    def _safe(self, value: Any, key: str = '') -> Any:
        if re.search(r'(?i)(api[_-]?key|authorization|password|secret|internal[_-]?token)', key):
            return '[REDACTED]'
        if isinstance(value, dict):
            return {str(k): self._safe(v, str(k)) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [self._safe(v) for v in value]
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, '[REDACTED]')
            value = re.sub(r'(?i)\bsk-(?:ant-)?[a-z0-9_-]{12,}', '[REDACTED]', value)
            value = re.sub(r'(?i)\bBearer\s+[a-z0-9._~+/=-]+', 'Bearer [REDACTED]', value)
        return value

    async def registrar(self, tipo: str, **dados: Any) -> None:
        async with self._lock:
            body = self._safe({'seq': len(self.linhas) + 1, 'ts': now(), 'sessao': self.sessao,
                              'tipo': tipo, **dados, 'estado': dict(self.estado)})
            line, digest = chain(self.hash, body)
            try:
                await asyncio.to_thread(self.store.write, 'eventos.jsonl',
                                        ('\n'.join([*self.linhas, line]) + '\n').encode())
            except Exception:
                raise FalhaAuditoria('Nao foi possivel gravar a auditoria do enriquecimento') from None
            self.linhas.append(line)
            self.hash = digest

    async def finalizar(self, **resumo: Any) -> None:
        async with self._lock:
            data = self._safe({'sessao': self.sessao, **resumo, 'estado_final': dict(self.estado),
                              'eventos': len(self.linhas), 'hash_final': self.hash})
            try:
                await asyncio.to_thread(self.store.write, 'sessao.json',
                    json.dumps(data, ensure_ascii=False, indent=2).encode())
            except Exception:
                raise FalhaAuditoria('Nao foi possivel finalizar a auditoria do enriquecimento') from None


def verificar_sessao(prefixo: str, client=None) -> dict:
    """Validate sequence/hash/session linkage, final status and summary consistency."""
    # Reading an existing session must never create/reserve its directory.
    store = object.__new__(ArquivosAuditoria)
    store.prefixo, store.s3, store.client = prefixo, prefixo.startswith('s3://'), client
    if store.s3:
        parsed = urlsplit(prefixo)
        store.bucket, store.key = parsed.netloc, parsed.path.strip('/')
        if client is None:
            import boto3
            store.client = boto3.client('s3')
    problems, count, previous, session = [], 0, GENESIS, None
    status = None
    try:
        lines = store.read('eventos.jsonl').decode().splitlines()
        last = {}
        for count, line in enumerate(lines, 1):
            event = json.loads(line)
            stored = event.pop('hash')
            _, digest = chain(previous, event)
            session = session or event['sessao']
            if (event['seq'] != count or digest != stored or event['sessao'] != session
                    or not event.get('ts')):
                raise ValueError('Invalid hash chain')
            previous, last = digest, event
        summary = json.loads(store.read('sessao.json'))
        status = summary.get('status')
        if (not lines or summary['eventos'] != count or summary['hash_final'] != previous
                or summary['sessao'] != session or last.get('tipo') != 'fim'
                or last.get('status') != status or summary.get('estado_final') != last.get('estado')):
            raise ValueError('Summary mismatch')
    except Exception:  # malformed/unavailable local or S3 audit is invalid, never provider detail
        problems.append('Eventos invalidos, cadeia alterada ou sessao.json ausente/inconsistente')
    return {'valido': not problems, 'problemas': problems, 'eventos': count, 'status': status}


def main() -> None:
    """Verify a local/S3 session without model calls or source mutations."""
    parser = argparse.ArgumentParser(description='Verifica a auditoria do agente de enriquecimento')
    parser.add_argument('prefixo', help='Pasta ou s3://.../<sessao>')
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    result = verificar_sessao(arguments.prefixo)
    logging.getLogger(__name__).info('Verificacao: %s', json.dumps(result, ensure_ascii=False))
    if not result['valido']:
        raise SystemExit(1)
