"""SANEAMENTO: the cadastro pipeline applied to a batch of registered materials (plan section 6).

It never writes master data: every finding becomes a proposal (SUGERIDA) that the cadastrista
approves and applies through ``PUT /v1/materiais/{codigo}``. Findings:
- BLOQUEIO_DUPLICATA: another ACTIVE material matches every decisive attribute (kept code = the
  oldest, i.e. the smallest number — plan D27);
- CORRECAO of NCM: flagged for the tax team (``exige_fiscal``), never applied by this service;
- CORRECAO of unit: only when the current unit is a spelling of the class standard (plan D28);
- ENRIQUECIMENTO: values found by the worker-service, with their source.
"""

import json
import logging
from collections import Counter

from cadastro.dominio.especificacao import AtributoEspec, Especificacao, Valor
from cadastro.etapas.classifica import classificar
from cadastro.etapas.decide import comparar
from cadastro.normaliza.texto import normalize_unit
from cadastro.orquestrador.pipeline import Contexto, _atributos_do_legado, _candidatos, _enriquecer
from cadastro.portas.modelos import RequisicaoBusca
from cadastro.validacao.aplicabilidade import atributos_decisivos
from cadastro.validacao.regras import v06_formato_ncm, v07_ncm_classe

logger = logging.getLogger(__name__)

LIMITE_LOTE = 50  # each item may cost LLM calls; the whole base is never processed in one go
_LEASE = "15 minutes"


async def _um(conn, sql, params=()):
    return await (await conn.execute(sql, params)).fetchone()


async def _propor(ctx: Contexto, lote_id: int, tipo: str, alvo: str, dados: dict, *, exige_fiscal: bool = False,
                  evidencias: list | None = None, chave_dedupe: str | None = None) -> bool:
    """Create a SUGERIDA proposal unless an equivalent one is still open."""
    async with ctx.pool.connection() as conn, conn.transaction():
        aberta = await _um(
            conn,
            "SELECT 1 AS ok FROM proposta WHERE tipo = ? AND alvo = ? AND status IN ('SUGERIDA', 'APROVADA') "
            "AND coalesce(dados->>'chave', '') = ?",
            (tipo, alvo, chave_dedupe or ""),
        )
        if aberta:
            return False
        versao = (await _um(conn, "SELECT versao FROM material WHERE codigo = ?", (alvo,)) or {}).get("versao")
        linha = await _um(
            conn,
            "INSERT INTO proposta (tipo, origem, alvo, lote_id, dados, evidencias, exige_fiscal, status, versao_material) "
            "VALUES (?, 'SANEAMENTO', ?, ?, ?, ?, ?, 'SUGERIDA', ?) RETURNING id",
            (tipo, alvo, lote_id, json.dumps({**dados, "chave": chave_dedupe or ""}, ensure_ascii=False, default=str),
             json.dumps(evidencias or [], ensure_ascii=False, default=str), exige_fiscal, versao),
        )
        await conn.execute("INSERT INTO proposta_historico (proposta_id, status_para, autor) VALUES (?, 'SUGERIDA', 'sistema')",
                           (linha["id"],))
    return True


async def _spec_material(ctx: Contexto, material: dict, id_pdm: str, substantivo: str | None) -> Especificacao | None:
    async with ctx.pool.connection() as conn:
        attrs = await (await conn.execute(
            "SELECT atributo, valor_original, valor_normalizado, estado, modo FROM material_atributo WHERE codigo = ?",
            (material["codigo"],),
        )).fetchall()
    classe = ctx.pdm.classe(id_pdm)
    if not attrs:
        extraidos = await _atributos_do_legado(ctx, material, classe)
        if not extraidos:
            return None
        attrs = [{"atributo": n, "valor_original": v.valor, "valor_normalizado": v.valor, "estado": v.estado, "modo": "extraido"}
                 for n, v in extraidos.items()]
    obrig = {a.atributo: a.obrigatorio for a in classe.atributos}
    return Especificacao(
        pedido_id=material["codigo"], caminho="NORMAL", id_pdm=id_pdm, substantivo=substantivo,
        texto_original=material["descricao_longa_original"] or "", texto_normalizado=material["texto_busca"] or "",
        atributos=[AtributoEspec(atributo=a["atributo"], valor_original=a["valor_original"],
                                 valor_normalizado=a["valor_normalizado"], estado=a["estado"],
                                 obrigatorio=obrig.get(a["atributo"], False), modo=a["modo"]) for a in attrs],
        fabricante=Valor(original=material["fabricante"], normalizado=material["fabricante"]) if material["fabricante"] else None,
        referencia_fabricante=(Valor(original=material["referencia_fabricante"], normalizado=material["referencia_fabricante"])
                               if material["referencia_fabricante"] else None),
        unidade=material["unidade"], ncm=material["ncm"],
    )


async def sanear_material(ctx: Contexto, lote_id: int, material: dict, contagens: Counter) -> None:
    """Run the pipeline on one registered material and record proposals."""
    cls = await classificar(
        material["descricao_longa_original"] or material["descricao_longa"] or "", None, material["grupo_mercadoria"],
        ctx.pdm, ctx.heuristica, ctx.llm, ctx.settings.cadastro_llm_model_classifica,
    )
    async with ctx.pool.connection() as conn:
        await conn.execute(
            "INSERT INTO classificacao (entidade, chave, resultado, camada, regra, candidatos, modelo) "
            "VALUES ('MATERIAL', ?, ?, ?, ?, ?, ?)",
            (material["codigo"], cls.resultado, cls.camada, cls.regra, cls.candidatos, cls.modelo),
        )
    contagens[f"classificados_{cls.camada}"] += 1
    classe = ctx.pdm.classe(cls.id_pdm)
    if classe is None:
        contagens["sem_classe"] += 1
        return
    spec = await _spec_material(ctx, material, classe.id_pdm, cls.substantivo)
    if spec is None:
        contagens["sem_atributos"] += 1
        return

    if v06_formato_ncm(spec) or v07_ncm_classe(spec, classe)[0]:
        sugeridos = sorted(classe.ncms)
        if await _propor(ctx, lote_id, "CORRECAO", material["codigo"],
                         {"campo": "ncm", "valor_atual": material["ncm"], "sugeridos": sugeridos,
                          "motivo": "NCM incompatível com a classe; decisão do fiscal"},
                         exige_fiscal=True, chave_dedupe="ncm"):
            contagens["proposta_CORRECAO_NCM"] += 1

    unidade = material["unidade"]
    if unidade and unidade != classe.unidade_padrao:
        if normalize_unit(unidade)[0] == classe.unidade_padrao:
            if await _propor(ctx, lote_id, "CORRECAO", material["codigo"],
                             {"campo": "unidade", "valor_atual": unidade, "valor": classe.unidade_padrao},
                             chave_dedupe="unidade"):
                contagens["proposta_CORRECAO_UNIDADE"] += 1
        else:
            contagens["unidade_divergente_sem_fator"] += 1

    resposta = await ctx.portas.busca.similares(
        RequisicaoBusca(especificacao=spec, escopo=["BASE"], excluir_chaves=[material["codigo"]]))
    if not resposta.busca_completa:
        contagens["busca_incompleta"] += 1
    decisivos = atributos_decisivos(classe, spec)
    mesmos = {}
    for cand in await _candidatos(ctx, spec, classe, resposta):
        if cand.status == "ATIVO":
            comp = comparar(spec, decisivos, cand)
            if comp.julgamento == "MESMO":
                mesmos[cand.chave] = comp
    if mesmos:
        # One kept code for the whole group of equal materials: the oldest (smallest number).
        grupo = sorted([material["codigo"], *mesmos], key=lambda c: (len(c), c))
        mantido = grupo[0]
        for bloqueado in grupo[1:]:
            comp = mesmos.get(bloqueado) or mesmos.get(mantido)
            if await _propor(ctx, lote_id, "BLOQUEIO_DUPLICATA", bloqueado, {"codigo_ativo": mantido},
                             evidencias=[{"comparacao": [a.__dict__ for a in comp.atributos]}], chave_dedupe=mantido):
                contagens["proposta_BLOQUEIO_DUPLICATA"] += 1

    enriquecida = await _enriquecer(ctx, classe, spec, None)
    for a in enriquecida.atributos:
        if a.enriquecido:
            evid = a.evidencias[0].model_dump(mode="json") if a.evidencias else {}
            if await _propor(ctx, lote_id, "ENRIQUECIMENTO", material["codigo"],
                             {"atributo": a.atributo, "valor": a.valor_normalizado, "evidencia": evid},
                             evidencias=[evid], chave_dedupe=a.atributo):
                contagens["proposta_ENRIQUECIMENTO"] += 1


SQL_REIVINDICAR_LOTE = """
UPDATE lote_saneamento SET status = 'EM_PROCESSAMENTO', bloqueado_ate = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '+5 minutes'), atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
WHERE id = (
    SELECT id FROM lote_saneamento
    WHERE status = 'PENDENTE' OR (status = 'EM_PROCESSAMENTO' AND bloqueado_ate < strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
    ORDER BY id LIMIT 1
)
RETURNING *
"""


async def processar_lote(ctx: Contexto) -> int | None:
    """Claim and process one pending batch; returns its id, or None when there is none."""
    async with ctx.pool.connection() as conn:
        lote = await _um(conn, SQL_REIVINDICAR_LOTE)
    if lote is None:
        return None
    escopo = lote["escopo"]
    async with ctx.pool.connection() as conn:
        if escopo.get("codigos"):
            materiais = await (await conn.execute(
                "SELECT * FROM material WHERE codigo IN (SELECT value FROM json_each(?)) AND status = 'ATIVO' ORDER BY codigo LIMIT ?",
                (escopo["codigos"], escopo["limite"]))).fetchall()
        else:
            materiais = await (await conn.execute(
                "SELECT * FROM material WHERE id_pdm = ? AND status = 'ATIVO' ORDER BY codigo LIMIT ?",
                (escopo["id_pdm"], escopo["limite"]))).fetchall()
    contagens: Counter = Counter()
    for i, material in enumerate(materiais, 1):
        try:
            await sanear_material(ctx, lote["id"], material, contagens)
        except Exception as e:  # noqa: BLE001 - one bad item must not stop the batch
            logger.error("Saneamento of %s failed: %s", material["codigo"], e, exc_info=e)
            contagens["falhas"] += 1
        async with ctx.pool.connection() as conn:
            await conn.execute("UPDATE lote_saneamento SET processados = ?, contagens = ?, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') "
                               "WHERE id = ?", (i, json.dumps(dict(contagens)), lote["id"]))
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE lote_saneamento SET status = 'CONCLUIDO', total = ?, processados = ?, "
                           "contagens = ?, bloqueado_ate = NULL, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE id = ?",
                           (len(materiais), len(materiais), json.dumps(dict(contagens)), lote["id"]))
    logger.info("Saneamento batch %s done: %s", lote["id"], dict(contagens))
    return lote["id"]
