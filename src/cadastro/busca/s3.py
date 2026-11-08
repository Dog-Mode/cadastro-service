"""Bounded read-only approved S3 snapshot plus append-only approved publications."""

import csv
import hashlib
import io
import json
from urllib.parse import urlsplit


class FonteS3:
    """Follow one immutable execution pointer; never mutate master files or rely on timestamps."""

    def __init__(self, manifest_uri: str, novos_prefixo: str = '', client=None,
                 max_bytes: int = 32 * 1024 * 1024, max_objects: int = 10000):
        uri = urlsplit(manifest_uri)
        if uri.scheme != 's3' or not uri.netloc or not uri.path.endswith('/vigente.json'):
            raise ValueError('Configure a full s3://.../vigente.json URI')
        self.bucket, self.key = uri.netloc, uri.path.lstrip('/')
        prefix = urlsplit(novos_prefixo) if novos_prefixo else None
        if prefix and (prefix.scheme != 's3' or prefix.netloc != self.bucket):
            raise ValueError('New publications must use the same S3 bucket')
        self.prefix = prefix.path.lstrip('/').rstrip('/') + '/' if prefix else ''
        self.client, self.max_bytes, self.max_objects = client, max_bytes, max_objects

    def _get(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response['Body']
        try:
            if response.get('ContentLength', 0) > self.max_bytes:
                raise ValueError('Source too large')
            data = body.read(self.max_bytes + 1)
            if len(data) > self.max_bytes:
                raise ValueError('Source too large')
            return data
        finally:
            body.close()

    @staticmethod
    def _material(row: dict, source: str, id_pdm=None) -> dict:
        code = row.get('CODIGO_MATERIAL')
        if not isinstance(code, str) or not code.strip():
            raise ValueError('Material code must be a nonempty string')
        if row.get('STATUS', 'ATIVO') not in ('ATIVO', 'BLOQUEADO', 'OBSOLETO'):
            raise ValueError('Unsupported material status')
        return {'codigo': code, 'descricao_longa': row.get('DESCRICAO_LONGA', ''),
                'descricao_longa_original': row.get('DESCRICAO_LONGA', ''),
                'fabricante': row.get('FABRICANTE'), 'referencia_fabricante': row.get('REFERENCIA_FABRICANTE'),
                'status': row.get('STATUS', 'ATIVO'), 'id_pdm': id_pdm, 'origem': 'S3',
                'fonte_s3': source, 'atributos': {}, 'evidencias': {}, 'registro_real': False}

    def ler(self) -> tuple[list[dict], set[str]]:
        """Verify pointer hashes and merge by code. Unapproved publications are rejected."""
        if self.client is None:
            import boto3
            from botocore.config import Config

            self.client = boto3.client('s3', config=Config(connect_timeout=3, read_timeout=5,
                                       retries={'max_attempts': 1}))
        pointer = json.loads(self._get(self.key))
        if not pointer.get('aprovado_por') or not pointer.get('aprovado_em'):
            raise ValueError('Unapproved snapshot')
        execution = urlsplit(pointer['execucao'])
        if execution.scheme != 's3' or execution.netloc != self.bucket:
            raise ValueError('Snapshot execution must use the configured bucket')
        execution_key = execution.path.lstrip('/').rstrip('/')
        # The pointer names an immutable execution, not mutable files under vigente/.
        if '/execucoes/' not in '/' + execution_key + '/':
            raise ValueError('Snapshot must point to an immutable execution')
        objects = {}
        for name in ('base_materiais.csv', 'mapa_codigos.csv'):
            data = self._get(execution_key + '/' + name)
            if hashlib.sha256(data).hexdigest() != pointer['arquivos'][name]:
                raise ValueError('Snapshot hash mismatch')
            objects[name] = data
        rows = list(csv.DictReader(io.StringIO(objects['base_materiais.csv'].decode('utf-8-sig')), delimiter=';'))
        materials = {}
        for row in rows:
            m = self._material(row, pointer['execucao'] + '/base_materiais.csv')
            if m['codigo'] in materials:
                raise ValueError('Duplicate snapshot code')
            materials[m['codigo']] = m
        mapping = csv.DictReader(io.StringIO(objects['mapa_codigos.csv'].decode('utf-8-sig')), delimiter=';')
        if mapping.fieldnames != ['CODIGO_ORIGEM', 'CODIGO_VIGENTE']:
            raise ValueError('Invalid accumulated map columns')
        absorbed = {r['CODIGO_ORIGEM'] for r in mapping if r['CODIGO_ORIGEM'] != r['CODIGO_VIGENTE']}
        count = 0
        if self.prefix:
            for page in self.client.get_paginator('list_objects_v2').paginate(Bucket=self.bucket, Prefix=self.prefix):
                for obj in page.get('Contents', []):
                    if not obj['Key'].endswith('.json'):
                        continue
                    count += 1
                    if count > self.max_objects:
                        raise ValueError('Publication limit exceeded')
                    publication = json.loads(self._get(obj['Key']))
                    if not publication.get('cadastrado_por') or not publication.get('cadastrado_em'):
                        raise ValueError('Unapproved publication')
                    material = self._material(publication['material'], f"s3://{self.bucket}/{obj['Key']}",
                                              publication.get('id_pdm'))
                    # Already consolidated codes are not reintroduced by older JSON objects.
                    if material['codigo'] in materials or material['codigo'] in absorbed:
                        continue
                    materials[material['codigo']] = material
        return [m for k, m in materials.items() if k not in absorbed], absorbed
