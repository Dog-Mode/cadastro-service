"""Publish approved registrations and consume the versioned shared material-file contract."""
import asyncio
import csv
import hashlib
import io
import json
import logging
from urllib.parse import urlsplit
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


from cadastro.servicos.comum import conflito, evento
from cadastro.store.eventos import dados_material
from cadastro.store.snapshot import Connection

logger = logging.getLogger(__name__)

COLUMNS = ("CODIGO_MATERIAL", "DESCRICAO_CURTA", "DESCRICAO_LONGA", "UNIDADE_MEDIDA", "NCM",
           "GRUPO_MERCADORIA", "FABRICANTE", "REFERENCIA_FABRICANTE", "CENTRO", "STATUS",
           "DATA_CRIACAO", "USUARIO_CRIACAO", "DATA_ULTIMA_MOVIMENTACAO", "ESTOQUE_ATUAL",
           "PRECO_MEDIO_UNITARIO")
FIELDS = ("codigo", "descricao_curta", "descricao_longa", "unidade", "ncm", "grupo_mercadoria",
          "fabricante", "referencia_fabricante", "centro", "status")


def _location(uri):
    url = urlsplit(uri)
    if url.scheme != "s3" or not url.netloc or not url.path.strip("/"):
        raise ValueError("Invalid shared-file S3 location")
    return url.netloc, url.path.lstrip("/")


def _client():
    return boto3.client("s3", config=Config(connect_timeout=3, read_timeout=10,
                                          retries={"max_attempts": 2}))


def _get(client, bucket, key):
    return client.get_object(Bucket=bucket, Key=key)["Body"].read()


def read_current(uri):
    bucket, key = _location(uri)
    client = _client()
    try:
        pointer = json.loads(_get(client, bucket, key))
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "NoSuchKey":
            return None
        raise
    target_bucket, prefix = _location(pointer["prefixo"])
    if target_bucket != bucket or not prefix.startswith(key.rsplit("/", 1)[0] + "/versoes/"):
        raise ValueError("Invalid shared-base pointer")
    result = []
    for name in ("base_materiais.csv", "mapa_codigos.csv"):
        raw = _get(client, bucket, prefix + "/" + name)
        if hashlib.sha256(raw).hexdigest() != pointer["arquivos"][name]:
            raise ValueError("Invalid shared-base hash")
        reader = csv.DictReader(io.StringIO(raw.decode()), delimiter=";")
        if name == "base_materiais.csv" and tuple(reader.fieldnames) != COLUMNS:
            raise ValueError("Invalid shared-base layout")
        result.append(list(reader))
    return pointer, *result


def publish(uri, payload):
    bucket, prefix = _location(uri)
    code = payload["material"]["CODIGO_MATERIAL"]
    if not code.isdigit():
        raise ValueError("Invalid material code")
    day = payload["cadastrado_em"][:10].replace("-", "/")
    key = prefix.rstrip("/") + "/" + day + "/" + code + ".json"
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    client = _client()
    try:
        client.put_object(Bucket=bucket, Key=key, Body=raw, IfNoneMatch="*")
    except ClientError as error:
        if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in (409, 412):
            raise
        if _get(client, bucket, key) != raw:
            raise ValueError("Conflicting material publication") from None


def approved_payload(material, request, actor, version):
    row = {column: None for column in COLUMNS}
    row.update({column: material.get(field) for column, field in zip(COLUMNS, FIELDS)})
    row["DATA_CRIACAO"] = str(material["criado_em"])
    row["USUARIO_CRIACAO"] = actor
    return {"material": row, "id_pdm": material["id_pdm"], "pedido": request,
            "checagem_duplicidade": {"resultado": "SEM_DUPLICATA", "base_vigente_versao": version},
            "cadastrado_por": actor, "cadastrado_em": str(material["criado_em"])}


async def _check_owned_version(conn: Connection, material: dict[str, Any]) -> None:
    key = "shared_material_version:" + material["codigo"]
    baseline = await (await conn.execute("SELECT value FROM sequence WHERE name = ?", (key,))).fetchone()
    expected = baseline["value"] if baseline else 1
    if material["versao"] != expected:
        logger.warning("Shared base conflicts with newer owned material %s", material["codigo"])
        raise conflito("BASE_COMPARTILHADA_CONFLITANTE",
                       "O material mudou no Cadastro. Revise a proposta antes de aplicar a base compartilhada.")


async def _record_shared_version(conn: Connection, material: dict[str, Any]) -> None:
    await conn.execute("INSERT INTO sequence (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                       ("shared_material_version:" + material["codigo"], material["versao"]))


async def synchronize(ctx):
    uri = ctx.settings.cadastro_vigente_uri
    if uri:
        current = await asyncio.to_thread(read_current, uri)
        if current:
            pointer, rows, mapping = current
            async with ctx.pool.connection() as conn:
                saved = await (await conn.execute("SELECT value FROM sequence WHERE name = 'shared_base_version'")).fetchone()
                if not saved or saved["value"] < pointer["versao"]:
                    for row in rows:
                        material = await (await conn.execute("SELECT * FROM material WHERE codigo = ?", (row["CODIGO_MATERIAL"],))).fetchone()
                        if material is None:
                            raise ValueError("Shared base contains a material not owned by Cadastro")
                        fields = ("descricao_curta", "descricao_longa", "texto_busca", "unidade", "ncm", "grupo_mercadoria", "fabricante", "referencia_fabricante")
                        values = (row["DESCRICAO_CURTA"], row["DESCRICAO_LONGA"], row["DESCRICAO_LONGA"], row["UNIDADE_MEDIDA"], row["NCM"], row["GRUPO_MERCADORIA"], row["FABRICANTE"], row["REFERENCIA_FABRICANTE"])
                        if any((material.get(field) or "") != value for field, value in zip(fields, values)):
                            await _check_owned_version(conn, material)
                            updated = await (await conn.execute("UPDATE material SET " + ", ".join(field + " = ?" for field in fields) + ", versao = versao + 1 WHERE codigo = ? RETURNING *", (*values, row["CODIGO_MATERIAL"]))).fetchone()
                            attributes = await (await conn.execute("SELECT * FROM material_atributo WHERE codigo = ?", (updated["codigo"],))).fetchall()
                            payload = dados_material(updated, attributes)
                            payload["saneamento_aprovado"] = {"vigente": pointer, "anterior": {key: str(value) if value is not None else None for key, value in material.items()}}
                            await evento(conn, "material.atualizado", updated["codigo"], updated["versao"], payload)
                            await _record_shared_version(conn, updated)
                    for row in mapping:
                        if row["SITUACAO"] == "ABSORVIDO":
                            material = await (await conn.execute("SELECT * FROM material WHERE codigo = ?", (row["CODIGO_ORIGINAL"],))).fetchone()
                            if material and (material["status"] != "BLOQUEADO" or material["codigo_ativo"] != row["CODIGO_SUGERIDO"]):
                                await _check_owned_version(conn, material)
                            blocked = await (await conn.execute("UPDATE material SET status = 'BLOQUEADO', codigo_ativo = ?, versao = versao + 1 WHERE codigo = ? AND (status <> 'BLOQUEADO' OR codigo_ativo IS NOT ?) RETURNING *", (row["CODIGO_SUGERIDO"], row["CODIGO_ORIGINAL"], row["CODIGO_SUGERIDO"]))).fetchone()
                            if blocked:
                                attributes = await (await conn.execute("SELECT * FROM material_atributo WHERE codigo = ?", (blocked["codigo"],))).fetchall()
                                payload = dados_material(blocked, attributes)
                                payload["saneamento_aprovado"] = pointer
                                await evento(conn, "material.bloqueado", blocked["codigo"], blocked["versao"], payload)
                                await _record_shared_version(conn, blocked)
                    await conn.execute("INSERT INTO sequence (name, value) VALUES ('shared_base_version', ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value", (pointer["versao"],))
    target = ctx.settings.cadastro_publicacao_prefixo
    if target:
        async with ctx.pool.connection() as conn:
            events = await (await conn.execute("SELECT evento_id, dados FROM outbox_evento WHERE tipo = 'material.criado' AND status = 'PENDENTE' AND json_extract(dados, '$.publicacao') IS NOT NULL ORDER BY evento_id LIMIT 20")).fetchall()
            for event in events:
                await asyncio.to_thread(publish, target, event["dados"]["publicacao"])
                await conn.execute("UPDATE outbox_evento SET status = 'ENTREGUE', entregue_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE evento_id = ?", (event["evento_id"],))
