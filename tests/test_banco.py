"""Migrations and the one-off ETL seed import."""

import sqlite3

import pytest

from cadastro.importacao.etl import ImportacaoInvalida, importar
from cadastro.store.db import aplicar_migracoes
from conftest import URL_TESTE

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]


async def _importar(banco, caminho):
    if hasattr(banco, "storage"):
        from cadastro.importacao.csv_seed import importar_csv
        return await importar_csv(caminho, banco.storage.uri)
    return importar(caminho, URL_TESTE)


def _sqlite_etl(caminho) -> None:
    """Minimal ETL output: 17 materials, the last 15 being the "real" ones."""
    c = sqlite3.connect(caminho)
    c.executescript(
        """
        CREATE TABLE pdm_classe (id_pdm, substantivo, qualificador, grupo_mercadoria, unidade_padrao,
            ncm, criterio_identidade);
        CREATE TABLE pdm_atributo (id_pdm, ordem, atributo, obrigatorio, quando_se_aplica, formato,
            valores_permitidos);
        CREATE TABLE pdm_ncm (id_pdm, ncm, regra, fonte_linha);
        CREATE TABLE pdm_unidade (unidade, descricao);
        CREATE TABLE pdm_grupo (grupo_mercadoria, descricao);
        CREATE TABLE pdm_substantivo (id_pdm, substantivo_qualificador);
        CREATE TABLE pdm_regra (regra);
        CREATE TABLE material (codigo_material, descricao_longa, descricao_curta, texto_busca, unidade,
            ncm, ncm_formato_valido, grupo_mercadoria, fabricante, referencia_fabricante, centro, status,
            substituto_indicado, id_pdm_proposto, classe_regra, classe_estado);
        CREATE TABLE raw_material (CODIGO_MATERIAL, DESCRICAO_LONGA, fonte_linha);
        CREATE TABLE raw_pedido (ID_PEDIDO, CANAL, TEXTO_SOLICITACAO, TIPO_ANEXO, CONTEUDO_ANEXO, CENTRO,
            URGENCIA, fonte_linha);
        CREATE TABLE pedido_anexo_campo (id_pedido, ordem, chave_original, chave, valor_original, valor);
        CREATE TABLE transformacao (entidade, chave, campo, valor_original, valor_normalizado, regra);
        CREATE TABLE flag (entidade, chave, tipo, severidade, detalhe);
        INSERT INTO pdm_classe VALUES ('PDM001','PARAFUSO','SEXTAVADO','FIX01','PC','7318.15.00',
            'ESPECIFICACAO TECNICA (ATRIBUTOS OBRIGATORIOS)');
        INSERT INTO pdm_atributo VALUES ('PDM001','4','CLASSE RESISTENCIA','S','sempre','lista de valores',
            '10.9 | 5.8 | 8.8');
        INSERT INTO pdm_ncm VALUES ('PDM001','7318.15.00','único para a classe', 2);
        INSERT INTO pdm_unidade VALUES ('PC','Peça');
        INSERT INTO pdm_grupo VALUES ('FIX01','FIXADORES');
        INSERT INTO pdm_substantivo VALUES ('PDM001','PARAFUSO SEXTAVADO');
        INSERT INTO pdm_regra VALUES ('1. regra'), ('2. regra');
        INSERT INTO raw_pedido VALUES ('SC-1','PORTAL','preciso de parafuso',NULL,NULL,'1100','NORMAL',2);
        INSERT INTO transformacao VALUES ('MATERIAL','00000001','NCM','73181500','7318.15.00','NCM');
        INSERT INTO flag VALUES ('MATERIAL','00000001','NCM_AUSENTE','ALTA','x');
        """
    )
    for i in range(1, 18):
        codigo = f"{i:08d}"
        status, sub = ("BLOQUEADO", "00000002") if i == 1 else ("ATIVO", None)
        c.execute(
            "INSERT INTO material VALUES (?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?)",
            (codigo, f"PARAFUSO SEXTAVADO {i}", "PARAF", f"PARAFUSO SEXTAVADO {i}", "PC", "7318.15.00",
             "FIX01", None, None, "1100", status, sub, "PDM001", "FRASE", None),
        )
        c.execute("INSERT INTO raw_material VALUES (?,?,?)", (codigo, f"parafuso sextavado {i}", i + 1))
    c.commit()
    c.close()


async def test_migracoes_idempotentes(banco):
    async with banco.connection() as conn:
        assert await aplicar_migracoes(conn) == []


async def test_importa_carga_inicial(banco, tmp_path):
    caminho = tmp_path / "materiais.sqlite"
    _sqlite_etl(caminho)
    assert await _importar(banco, caminho) == 17
    async with banco.connection() as conn:
        async def um(sql):
            return (await (await conn.execute(sql)).fetchone())

        assert (await um("SELECT count(*) AS n FROM material"))["n"] == 17
        bloqueado = await um("SELECT * FROM material WHERE codigo = '00000001'")
        assert bloqueado["codigo_ativo"] == "00000002"
        assert bloqueado["descricao_longa_original"] == "parafuso sextavado 1"
        assert (await um("SELECT count(*) AS n FROM material WHERE registro_real"))["n"] == 15
        assert (await um("SELECT registro_real FROM material WHERE codigo = '00000002'"))["registro_real"] is False
        assert (await um("SELECT count(*) AS n FROM outbox_evento WHERE tipo = 'material.criado'"))["n"] == 17
        attr = await um("SELECT * FROM pdm_atributo")
        assert attr["obrigatorio"] is True and attr["valores_permitidos"] == ["10.9", "5.8", "8.8"]
        pedido = await um("SELECT * FROM pedido")
        assert pedido["status"] == "IMPORTADO" and pedido["origem"] == "CARGA_INICIAL"
        assert (await um("SELECT count(*) AS n FROM transformacao"))["n"] == 1


async def test_recusa_importar_duas_vezes(banco, tmp_path):
    caminho = tmp_path / "materiais.sqlite"
    _sqlite_etl(caminho)
    await _importar(banco, caminho)
    with pytest.raises(ImportacaoInvalida, match="já foi importada"):
        await _importar(banco, caminho)


async def test_recusa_arquivo_que_nao_e_do_etl(banco, tmp_path):
    caminho = tmp_path / "outro.sqlite"
    sqlite3.connect(caminho).close()
    with pytest.raises(ImportacaoInvalida):
        await _importar(banco, caminho)


async def test_carrega_pdm_do_banco(banco, tmp_path):
    from cadastro.pdm.modelo import carregar_pdm

    caminho = tmp_path / "materiais.sqlite"
    _sqlite_etl(caminho)
    await _importar(banco, caminho)
    async with banco.connection() as conn:
        pdm = await carregar_pdm(conn)
    classe = pdm.classe("PDM001")
    assert classe.atributos[0].valores_permitidos == ("10.9", "5.8", "8.8")
    assert classe.ncms == frozenset({"7318.15.00"}) and "PC" in pdm.unidades
    assert classe.substantivos == ["PARAFUSO SEXTAVADO"]
