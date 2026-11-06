"""SANEAMENTO: proposals only, never writes (plan section 6)."""

import pytest

from banco_util import inserir_material, linha, linhas
from cadastro.orquestrador.saneamento import processar_lote
from cadastro.servicos.saneamento import criar_lote
from cadastro.api.seguranca import Identidade
from test_orquestrador import _ctx, _responder, _valvula_attrs

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]
CAMILA = Identidade(papel="cadastrista", usuario_id="camila")


async def test_lote_propoe_bloqueio_ncm_e_unidade_sem_gravar(banco, settings):
    ctx, _ = await _ctx(banco, settings, lambda pdm: _responder(pdm))
    attrs = {k: v for k, (v, _t) in _valvula_attrs(ctx.pdm).items()}
    desc = "VALVULA ESFERA 2POL 800# INOX F316 ROSCA NPT PLENA PTFE ALAVANCA"
    for codigo in ("10293847", "20384756", "10482213"):
        await inserir_material(banco, codigo, desc, "PDM040", attrs, ncm="8481.80.95")
    await inserir_material(banco, "24019866", "PORCA SEXTAVADA M16", "PDM003", {"TIPO": "SEXTAVADA"}, ncm="7318.15.00", unidade="UN")
    lote = await criar_lote(banco, None, ["10293847", "20384756", "10482213", "24019866"], 10, CAMILA)
    assert await processar_lote(ctx) == lote["lote_id"]
    props = await linhas(banco, "SELECT tipo, alvo, dados, exige_fiscal FROM proposta ORDER BY id")
    bloqueios = {(p["alvo"], p["dados"]["codigo_ativo"]) for p in props if p["tipo"] == "BLOQUEIO_DUPLICATA"}
    assert bloqueios == {("20384756", "10293847"), ("10482213", "10293847")}
    ncm = [p for p in props if p["tipo"] == "CORRECAO" and p["dados"]["campo"] == "ncm"]
    assert len(ncm) == 1 and ncm[0]["exige_fiscal"] and "7318.16.00" in ncm[0]["dados"]["sugeridos"]
    assert any(p["dados"].get("campo") == "unidade" and p["dados"]["valor"] == "PC" for p in props)
    assert (await linha(banco, "SELECT count(*) AS n FROM material WHERE status <> 'ATIVO'"))["n"] == 0
    assert (await linha(banco, "SELECT status FROM lote_saneamento"))["status"] == "CONCLUIDO"
    assert await processar_lote(ctx) is None
