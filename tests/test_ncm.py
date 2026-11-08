"""Official NCM table loader and its effect on rule V-08."""

import json

import pytest

from cadastro.importacao.ncm import ArquivoNcmInvalido, carregar, ler_arquivo
from conftest import URL_TESTE

_SISCOMEX = {
    "Data_Ultima_Atualizacao_NCM": "Vigente em 01/01/2026",
    "Nomenclaturas": [
        {"Codigo": "73.18", "Descricao": "Parafusos...", "Data_Inicio": "01/04/2022", "Data_Fim": "31/12/9999"},
        {"Codigo": "7318.15.00", "Descricao": "-- Outros parafusos", "Data_Inicio": "01/04/2022", "Data_Fim": "31/12/9999"},
        {"Codigo": "7318.16.00", "Descricao": "-- Porcas", "Data_Inicio": "01/04/2022", "Data_Fim": "31/12/9999"},
        {"Codigo": "8481.80.99", "Descricao": "-- Antigo", "Data_Inicio": "01/01/2017", "Data_Fim": "31/03/2022"},
    ],
}


def _arquivo(tmp_path, dados, nome="ncm_2026-11-06.json"):
    p = tmp_path / nome
    p.write_text(json.dumps(dados), encoding="utf-8")
    return p


def test_le_so_codigos_de_8_digitos(tmp_path):
    linhas, data = ler_arquivo(_arquivo(tmp_path, _SISCOMEX))
    assert [c for c, *_ in linhas] == ["7318.15.00", "7318.16.00", "8481.80.99"]
    assert str(data) == "2026-11-06"
    assert linhas[0][3] is None  # 31/12/9999 = open-ended


@pytest.mark.parametrize(
    "dados, nome, trecho",
    [
        (_SISCOMEX, "tabela.json", "ncm_AAAA-MM-DD"),
        ({"outra": []}, "ncm_2026-11-06.json", "Nomenclaturas"),
        ({"Nomenclaturas": [{"Descricao": "x"}]}, "ncm_2026-11-06.json", "Codigo"),
        ({"Nomenclaturas": [{"Codigo": "7318.15.00", "Data_Inicio": "2022-04-01"}]}, "ncm_2026-11-06.json", "dd/mm"),
        ({"Nomenclaturas": [{"Codigo": "73"}]}, "ncm_2026-11-06.json", "8 dígitos"),
    ],
    ids=["nome-sem-data", "sem-lista", "item-sem-codigo", "data-iso", "sem-codigo-completo"],
)
def test_formato_inesperado_e_recusado(tmp_path, dados, nome, trecho):
    with pytest.raises(ArquivoNcmInvalido, match=trecho):
        ler_arquivo(_arquivo(tmp_path, dados, nome))


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_carga_upsert_e_v08(banco, tmp_path, settings):
    from banco_util import linha
    from cadastro.orquestrador.pipeline import _ncm_vigente

    class _Ctx:
        pool = banco

    assert await _ncm_vigente(_Ctx, "7318.15.00") is None  # empty table: not verified
    async def load(path):
        if hasattr(banco, "storage"):
            from cadastro.importacao.ncm import carregar_csv
            return await carregar_csv(path, banco.storage.uri)
        return carregar(path, URL_TESTE)
    assert await load(_arquivo(tmp_path, _SISCOMEX)) == 3
    assert await load(_arquivo(tmp_path, _SISCOMEX, "ncm_2026-12-01.json")) == 3
    total = await linha(banco, "SELECT count(*) AS n, max(data_download) AS d FROM ncm_oficial")
    assert total["n"] == 3 and str(total["d"]) == "2026-12-01"
    assert await _ncm_vigente(_Ctx, "7318.16.00") is True
    assert await _ncm_vigente(_Ctx, "8481.80.99") is False  # expired
    assert await _ncm_vigente(_Ctx, "9999.99.99") is False
