"""Approved snapshot + new records, integrity, absorbed codes and bounded reads."""

import hashlib
import io
import json

import pytest

from cadastro.busca.s3 import FonteS3


class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        value = self.objects[Key]
        return {'Body': io.BytesIO(value), 'ContentLength': len(value)}

    def get_paginator(self, _):
        return self

    def paginate(self, Bucket, Prefix):
        return [{'Contents': [{'Key': k} for k in sorted(self.objects) if k.startswith(Prefix)]}]


def source():
    s3 = FakeS3()
    csv = b'CODIGO_MATERIAL;DESCRICAO_LONGA;STATUS\n001;ROLAMENTO;ATIVO\n'
    mapping = b'CODIGO_ORIGEM;CODIGO_VIGENTE\n002;001\n'
    s3.objects = {'san/execucoes/run/base_materiais.csv': csv,
                  'san/execucoes/run/mapa_codigos.csv': mapping}
    pointer = {'execucao': 's3://bucket/san/execucoes/run', 'aprovado_por': 'camila',
        'aprovado_em': '2026-11-08T12:00:00Z',
        'arquivos': {'base_materiais.csv': hashlib.sha256(csv).hexdigest(),
                     'mapa_codigos.csv': hashlib.sha256(mapping).hexdigest()}}
    s3.objects['san/vigente/vigente.json'] = json.dumps(pointer).encode()
    return FonteS3('s3://bucket/san/vigente/vigente.json', 's3://bucket/san/novos', client=s3), s3


def publish(s3, code, **kw):
    s3.objects[f'san/novos/{code}.json'] = json.dumps({'material': {'CODIGO_MATERIAL': code,
        'DESCRICAO_LONGA': 'NOVO ROLAMENTO', 'STATUS': 'ATIVO'}, 'cadastrado_por': 'camila',
        'cadastrado_em': '2026-11-07T00:00:00Z', **kw}).encode()


def test_snapshot_and_late_publications_keep_leading_zeros_and_exclude_absorbed():
    reader, s3 = source()
    publish(s3, '003')  # publication can arrive late; timestamp alone is not an inclusion cursor
    publish(s3, '002')
    publish(s3, '001')
    rows, absorbed = reader.ler()
    assert [m['codigo'] for m in rows] == ['001', '003']
    assert rows[0]['descricao_longa'] == 'ROLAMENTO'
    assert absorbed == {'002'}
    assert all(m['atributos'] == {} for m in rows)  # CSV text is not confirmed evidence


@pytest.mark.parametrize('change', ['hash', 'approval', 'bucket', 'mutable'])
def test_pointer_integrity_is_required(change):
    reader, s3 = source()
    key = 'san/vigente/vigente.json'
    pointer = json.loads(s3.objects[key])
    if change == 'hash':
        pointer['arquivos']['base_materiais.csv'] = 'bad'
    elif change == 'approval':
        pointer['aprovado_por'] = ''
    elif change == 'bucket':
        pointer['execucao'] = 's3://other/san/execucoes/run'
    else:
        pointer['execucao'] = 's3://bucket/san/vigente'
    s3.objects[key] = json.dumps(pointer).encode()
    with pytest.raises(ValueError):
        reader.ler()


def test_unapproved_or_oversized_publications_do_not_produce_partial_complete_base():
    reader, s3 = source()
    publish(s3, '003', cadastrado_por='')
    with pytest.raises(ValueError):
        reader.ler()
    reader.max_bytes = 10
    with pytest.raises(ValueError):
        reader.ler()
