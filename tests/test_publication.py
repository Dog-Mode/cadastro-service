import pytest
from cadastro.store.publication import COLUMNS, approved_payload, publish


def test_approved_export_preserves_complete_layout_and_authorship():
    material = dict(codigo="90000001", descricao_curta="TEST", descricao_longa="TEST ORIGINAL",
                    unidade="PC", ncm="7318.15.00", id_pdm="PDM001", criado_em="2026-11-08T12:00:00+00:00", status="ATIVO")
    payload = approved_payload(material, "request-1", "verified-user", 3)
    assert tuple(payload["material"]) == COLUMNS
    assert payload["cadastrado_por"] == "verified-user"
    assert payload["material"]["CODIGO_MATERIAL"] == "90000001"
    assert payload["checagem_duplicidade"]["base_vigente_versao"] == 3


def test_publication_is_create_only_and_replay_checks_exact_bytes(monkeypatch):
    from cadastro.store import publication
    from botocore.exceptions import ClientError
    import io
    import pytest

    stored = {}
    class S3:
        def put_object(self, **request):
            assert request["IfNoneMatch"] == "*"
            if request["Key"] in stored:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
            stored[request["Key"]] = request["Body"]
        def get_object(self, **request):
            return {"Body": io.BytesIO(stored[request["Key"]])}
    monkeypatch.setattr(publication, "_client", lambda: S3())
    value = {"material": {"CODIGO_MATERIAL": "9001"}, "cadastrado_em": "2026-11-08T12:00:00+00:00"}
    publish("s3://bucket/novos", value)
    publish("s3://bucket/novos", value)
    assert len(stored) == 1
    value["extra"] = "conflicting"
    with pytest.raises(ValueError):
        publish("s3://bucket/novos", value)


@pytest.mark.asyncio(loop_scope="session")
async def test_shared_base_sync_preserves_original_and_records_approval(banco, settings, monkeypatch):
    from types import SimpleNamespace
    from cadastro.store import publication
    from banco_util import inserir_material, linha
    await inserir_material(banco, "9001", "ORIGINAL", None)
    await inserir_material(banco, "9002", "DUPLICATE ORIGINAL", None)
    row = {column: "" for column in COLUMNS}
    row.update(CODIGO_MATERIAL="9001", DESCRICAO_LONGA="APPROVED", STATUS="ATIVO", UNIDADE_MEDIDA="PC")
    pointer = {"versao": 1, "aprovado_por": "verified-user"}
    monkeypatch.setattr(publication, "read_current", lambda uri: (pointer, [row], [{"CODIGO_ORIGINAL": "9002", "CODIGO_SUGERIDO": "9001", "SITUACAO": "ABSORVIDO"}]))
    ctx = SimpleNamespace(pool=banco, settings=settings.model_copy(update={"cadastro_vigente_uri": "s3://bucket/vigente/vigente.json"}))
    await publication.synchronize(ctx)
    material = await linha(banco, "SELECT * FROM material WHERE codigo = '9001'")
    assert material["descricao_longa"] == "APPROVED"
    assert material["descricao_longa_original"] == "ORIGINAL"
    event = await linha(banco, "SELECT dados FROM outbox_evento WHERE tipo = 'material.atualizado'")
    assert event["dados"]["saneamento_aprovado"]["vigente"] == pointer
    assert event["dados"]["saneamento_aprovado"]["anterior"]["descricao_longa"] == "ORIGINAL"
    await publication.synchronize(ctx)
    saved = await linha(banco, "SELECT value FROM sequence WHERE name = 'shared_base_version'")
    assert saved["value"] == 1
    blocked = await linha(banco, "SELECT * FROM material WHERE codigo = '9002'")
    assert blocked["status"] == "BLOQUEADO" and blocked["codigo_ativo"] == "9001"
    event = await linha(banco, "SELECT dados FROM outbox_evento WHERE tipo = 'material.bloqueado'")
    assert event["dados"]["saneamento_aprovado"] == pointer


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("changed", ["canonical", "absorbed", "unchanged-baseline"])
async def test_shared_base_never_overwrites_independent_approved_changes(banco, settings, monkeypatch, changed):
    from types import SimpleNamespace
    from cadastro.api.erros import ErroApi
    from cadastro.store import publication
    from banco_util import inserir_material, linha

    await inserir_material(banco, "9101", "ORIGINAL", None)
    await inserir_material(banco, "9102", "ORIGINAL DUPLICATE", None)
    row = {column: "" for column in COLUMNS}
    row.update(CODIGO_MATERIAL="9101", DESCRICAO_LONGA="APPROVED SHARED", STATUS="ATIVO", UNIDADE_MEDIDA="PC")
    pointer = {"versao": 1, "aprovado_por": "verified-user"}
    mapping = []
    monkeypatch.setattr(publication, "read_current", lambda uri: (pointer, [row], mapping))
    ctx = SimpleNamespace(pool=banco, settings=settings.model_copy(update={"cadastro_vigente_uri": "s3://bucket/vigente/vigente.json"}))
    await publication.synchronize(ctx)
    async with banco.connection() as conn:
        if changed == "canonical":
            await conn.execute("UPDATE material SET descricao_longa = 'NEW APPROVED VALUE', versao = versao + 1 WHERE codigo = '9101'")
        elif changed == "absorbed":
            await conn.execute("UPDATE material SET descricao_longa = 'NEW APPROVED VALUE', versao = versao + 1 WHERE codigo = '9102'")
            mapping.append({"CODIGO_ORIGINAL": "9102", "CODIGO_SUGERIDO": "9101", "SITUACAO": "ABSORVIDO"})
        else:
            await conn.execute("UPDATE material SET versao = versao + 1 WHERE codigo = '9101'")
    pointer["versao"] = 2
    if changed == "unchanged-baseline":
        await publication.synchronize(ctx)
        baseline = await linha(banco, "SELECT value FROM sequence WHERE name = 'shared_material_version:9101'")
        assert baseline["value"] == 2
        pointer["versao"] = 3
        row["DESCRICAO_LONGA"] = "STALE SHARED CHANGE"
    with pytest.raises(ErroApi) as error:
        await publication.synchronize(ctx)
    assert error.value.status == 409
    target = "9102" if changed == "absorbed" else "9101"
    material = await linha(banco, "SELECT * FROM material WHERE codigo = ?", (target,))
    if changed != "unchanged-baseline":
        assert material["descricao_longa"] == "NEW APPROVED VALUE"
    assert material["status"] == "ATIVO"


@pytest.mark.asyncio(loop_scope="session")
async def test_first_shared_base_rejects_a_newer_owned_material(banco, settings, monkeypatch):
    from types import SimpleNamespace
    from cadastro.api.erros import ErroApi
    from cadastro.store import publication
    from banco_util import inserir_material, linha

    await inserir_material(banco, "9201", "APPROVED PRIVATE", None)
    async with banco.connection() as conn:
        await conn.execute("UPDATE material SET versao = 2 WHERE codigo = '9201'")
    row = {column: "" for column in COLUMNS}
    row.update(CODIGO_MATERIAL="9201", DESCRICAO_LONGA="OLDER SHARED", STATUS="ATIVO", UNIDADE_MEDIDA="PC")
    monkeypatch.setattr(publication, "read_current", lambda uri: ({"versao": 1}, [row], []))
    ctx = SimpleNamespace(pool=banco, settings=settings.model_copy(update={"cadastro_vigente_uri": "s3://bucket/vigente/vigente.json"}))
    with pytest.raises(ErroApi) as error:
        await publication.synchronize(ctx)
    assert error.value.status == 409
    material = await linha(banco, "SELECT * FROM material WHERE codigo = '9201'")
    assert material["descricao_longa"] == "APPROVED PRIVATE" and material["versao"] == 2
