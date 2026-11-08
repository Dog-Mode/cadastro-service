"""Writes to the master data: ``POST`` creates a material, ``PUT`` applies an approved proposal.

Nothing is ever deleted. Both writes re-run the deterministic validation inside the same
transaction that writes the material, its evidence and the outbox event.
"""

import logging
from datetime import UTC, datetime

from cadastro.store.snapshot import Connection as AsyncConnection

from cadastro.api.erros import ErroApi
from cadastro.api.esquemas import AplicarProposta, NovoMaterial
from cadastro.api.seguranca import Identidade
from cadastro.dominio.especificacao import AtributoEspec, Especificacao, Evidencia, Fonte, Valor
from cadastro.etapas.normaliza import normalizar
from cadastro.normaliza.texto import normalize_text
from cadastro.orquestrador.pipeline import FILA_ITEM_NOVO, FILA_SEM_PDM, Contexto
from cadastro.pdm.modelo import ClassePdm
from cadastro.servicos.comum import conflito, evento, jsonb, nao_encontrado, todos, um
from cadastro.store.eventos import dados_material
from cadastro.store.publication import approved_payload, synchronize
from cadastro.validacao.aplicabilidade import atributos_decisivos
from cadastro.validacao.regras import ContextoValidacao, descricao_padrao, v15_bloqueio, v16_proposta, validar

logger = logging.getLogger(__name__)


def _falhou(falhas, codigo: str = "VALIDACAO_FALHOU", status: int = 422) -> ErroApi:
    return ErroApi(status, codigo, "Validação falhou", [f.como_dict() for f in falhas])


async def _ncm_vigente(conn: AsyncConnection, ncm: str | None) -> bool | None:
    if not (await um(conn, "SELECT EXISTS (SELECT 1 FROM ncm_oficial) AS c"))["c"]:
        return None
    return bool(ncm) and (await um(
        conn, "SELECT 1 AS ok FROM ncm_oficial WHERE codigo = ? AND (fim_vigencia IS NULL OR fim_vigencia >= current_date)",
        (ncm,),
    )) is not None


async def _identidade_ativa(conn: AsyncConnection, classe: ClassePdm, spec: Especificacao) -> bool:
    """V-14: another ACTIVE material with the same decisive values (PDM rule 10)."""
    decisivos = atributos_decisivos(classe, spec)
    if classe.por_referencia:
        fab = spec.valor("FABRICANTE") or (spec.fabricante.normalizado if spec.fabricante else None)
        ref = spec.valor("REFERENCIA FABRICANTE") or (spec.referencia_fabricante.normalizado if spec.referencia_fabricante else None)
        return (await um(conn, "SELECT 1 AS ok FROM material WHERE status = 'ATIVO' AND id_pdm = ? AND fabricante = ? "
                               "AND referencia_fabricante = ? LIMIT 1", (classe.id_pdm, fab, ref))) is not None
    valores = {n: spec.valor(n) for n in decisivos}
    linhas = await todos(
        conn,
        "SELECT a.codigo, a.atributo, a.valor_normalizado FROM material_atributo a JOIN material m ON m.codigo = a.codigo "
        "WHERE m.status = 'ATIVO' AND m.id_pdm = ? AND a.estado = 'confirmado' AND a.atributo IN (SELECT value FROM json_each(?))",
        (classe.id_pdm, decisivos),
    )
    por_codigo: dict[str, dict[str, str]] = {}
    for linha in linhas:
        por_codigo.setdefault(linha["codigo"], {})[linha["atributo"]] = linha["valor_normalizado"]
    return any(attrs == valores for attrs in por_codigo.values())


def _especificacao_aprovada(base: Especificacao, corpo: NovoMaterial, aprovador: str) -> Especificacao:
    """Apply the cadastrista's approvals, corrections (with source) and rejections."""
    spec = base.model_copy(deep=True)
    agora = datetime.now(UTC).isoformat()
    for v in corpo.atributos:
        alvo = spec.atributo(v.atributo)
        if alvo is None:
            raise ErroApi(422, "ATRIBUTO_DESCONHECIDO", "Atributo fora do PDM da classe", [{"atributo": v.atributo}])
        if alvo.valor_normalizado != v.valor:
            if not (v.fonte_documento or "").strip():
                raise ErroApi(422, "FONTE_OBRIGATORIA", "Valor novo ou alterado exige a fonte",
                              [{"atributo": v.atributo, "motivo": "informe fonte_documento"}])
            alvo.valor_original, alvo.valor_normalizado = v.valor, v.valor
            alvo.evidencias = [Evidencia(fonte=Fonte(tipo="CADASTRISTA", documento=v.fonte_documento.strip(),
                                                     versao_data=agora), metodo="informado_pelo_solicitante",
                                         valor_original=v.valor)]
            alvo.enriquecido = False
        alvo.estado = "confirmado"
    for nome in corpo.rejeitar:
        alvo = spec.atributo(nome)
        if alvo is not None and alvo.estado == "proposto_aguardando_validacao":
            alvo.valor_normalizado, alvo.estado, alvo.evidencias, alvo.enriquecido = None, "nao_encontrado", [], False
    for a in spec.atributos:
        if a.estado == "proposto_aguardando_validacao":
            a.estado = "confirmado"  # approved by the cadastrista's write; the approval is recorded below
        for e in a.evidencias:
            e.aprovador = aprovador
    spec.unidade, spec.ncm = corpo.unidade, corpo.ncm
    if corpo.fabricante:
        spec.fabricante = Valor(original=corpo.fabricante)
    if corpo.referencia_fabricante:
        spec.referencia_fabricante = Valor(original=corpo.referencia_fabricante)
    return normalizar(spec)


async def criar(ctx: Contexto, corpo: NovoMaterial, quem: Identidade) -> dict:
    """Create a material from a queued request (cadastrista only)."""
    await synchronize(ctx)
    async with ctx.pool.connection() as conn, conn.transaction():
        p = await um(conn, "SELECT * FROM pedido WHERE id = ?", (corpo.pedido_id,))
        if p is None:
            raise nao_encontrado("Pedido")
        if p["status"] != "NA_FILA_CADASTRISTA" or p["fila"] not in (FILA_ITEM_NOVO, FILA_SEM_PDM):
            raise conflito("PEDIDO_NAO_PRONTO", "O pedido não está na fila de item novo ou sem PDM")
        if (p["fila"] == FILA_SEM_PDM) != corpo.pdm_pendente:
            raise ErroApi(422, "ENTRADA_INVALIDA", "pdm_pendente vale só (e sempre) para pedidos da fila SEM_PDM")
        decisao = await um(conn, "SELECT especificacao FROM decisao WHERE pedido_id = ? AND especificacao IS NOT NULL "
                                 "ORDER BY id DESC LIMIT 1", (p["id"],))
        if corpo.pdm_pendente:
            descricao = normalize_text(corpo.descricao or "")[0] or ""
            spec = Especificacao(pedido_id=p["id"], caminho="FORA_DO_PDM", texto_original=p["texto_original"],
                                 texto_normalizado=descricao, pdm_pendente=True, descricao_padrao=descricao,
                                 unidade=corpo.unidade, ncm=corpo.ncm)
            classe = None
        else:
            if not decisao or not decisao["especificacao"]:
                raise conflito("SEM_ESPECIFICACAO", "O pedido não tem especificação para cadastrar")
            spec = _especificacao_aprovada(Especificacao.model_validate(decisao["especificacao"]), corpo, quem.usuario_id)
            classe = ctx.pdm.classe(spec.id_pdm)
            spec.descricao_padrao = descricao_padrao(classe, spec)
        vigente = await _ncm_vigente(conn, spec.ncm)
        identidade = await _identidade_ativa(conn, classe, spec) if classe else bool(
            await um(conn, "SELECT 1 AS ok FROM material WHERE status = 'ATIVO' AND descricao_longa = ?", (spec.descricao_padrao,)))
        resultado = validar(spec, ctx.pdm, ContextoValidacao(
            ncm_vigente=lambda _c: vigente, allowlist=ctx.allowlist, na_gravacao=True, identidade_ja_ativa=identidade))
        if any(f.regra == "V-14" for f in resultado.falhas):
            raise _falhou(resultado.falhas, "IDENTIDADE_JA_ATIVA", 409)
        if not resultado.ok:
            raise _falhou(resultado.falhas)
        codigo = str((await um(conn, "UPDATE sequence SET value = value + 1 WHERE name = 'material_codigo_seq' RETURNING value AS n"))["n"])
        texto_busca = spec.descricao_padrao
        await conn.execute(
            "INSERT INTO material (codigo, descricao_longa, descricao_longa_original, descricao_curta, texto_busca, unidade, ncm, "
            "fabricante, referencia_fabricante, status, id_pdm, classe_regra, pdm_pendente, origem) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ATIVO', ?, ?, ?, 'CADASTRO')",
            (codigo, spec.descricao_padrao, p["texto_original"], (spec.descricao_padrao or "")[:40], texto_busca,
             spec.unidade, spec.ncm, spec.fabricante.normalizado if spec.fabricante else None,
             spec.referencia_fabricante.normalizado if spec.referencia_fabricante else None,
             spec.id_pdm, f"pedido {p['id']}", spec.pdm_pendente),
        )
        await _gravar_atributos(conn, codigo, spec.atributos, quem.usuario_id)
        material = await um(conn, "SELECT * FROM material WHERE codigo = ?", (codigo,))
        atributos = await todos(conn, "SELECT * FROM material_atributo WHERE codigo = ?", (codigo,))
        version = await um(conn, "SELECT value FROM sequence WHERE name = 'shared_base_version'")
        payload = dados_material(material, atributos)
        payload["publicacao"] = approved_payload(material, p["id"], quem.usuario_id, version["value"] if version else 0)
        await evento(conn, "material.criado", codigo, 1, payload)
        await conn.execute("UPDATE pedido SET status = 'CONCLUIDO', fila = NULL, codigo_material = ?, versao = versao + 1, "
                           "atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE id = ?", (codigo, p["id"]))
        await conn.execute(
            "INSERT INTO decisao (pedido_id, rodada, saida, especificacao, validacao, pergunta, responsavel) "
            "VALUES (?, ?, 'CADASTRADO', ?, ?, ?, ?)",
            (p["id"], p["rodada"], jsonb(spec.model_dump(mode="json")), jsonb(resultado.como_dict()),
             corpo.justificativa, quem.usuario_id),
        )
        if p["caminho"] == "FORA_DO_PDM":
            await evento(conn, "pedido.encerrado", p["id"], p["versao"] + 1, {"status": "CONCLUIDO", "texto_normalizado": "", "atributos": []})
    logger.info("Material %s created from request %s by %s", codigo, p["id"], quem.usuario_id)
    return {"codigo": codigo, "status": "ATIVO", "descricao_padrao": spec.descricao_padrao,
            "validacao": resultado.como_dict()}


async def _gravar_atributos(conn: AsyncConnection, codigo: str, atributos: list[AtributoEspec], aprovador: str) -> None:
    for a in atributos:
        await conn.execute(
            "INSERT INTO material_atributo (codigo, atributo, valor_original, valor_normalizado, estado, modo) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (codigo, atributo) DO UPDATE SET "
            "valor_original = EXCLUDED.valor_original, valor_normalizado = EXCLUDED.valor_normalizado, "
            "estado = EXCLUDED.estado, modo = EXCLUDED.modo",
            (codigo, a.atributo, a.valor_original, a.valor_normalizado, a.estado, a.modo),
        )
        for e in a.evidencias:
            await conn.execute(
                "INSERT INTO evidencia (entidade, chave, atributo, valor, valor_original, fonte_tipo, fonte_documento, "
                "fonte_dominio, variante_descrita, localizacao, versao_data, metodo, status, aprovador, aprovado_em) "
                "VALUES ('MATERIAL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CONFIRMADO', ?, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))",
                (codigo, a.atributo, a.valor_normalizado, e.valor_original, e.fonte.tipo, e.fonte.documento,
                 e.fonte.dominio, e.fonte.variante_descrita, e.fonte.localizacao, e.fonte.versao_data, e.metodo, aprovador),
            )


async def aplicar_proposta(ctx: Contexto, codigo: str, corpo: AplicarProposta, quem: Identidade) -> dict:
    """Apply an APPROVED proposal to a material (cadastrista only)."""
    async with ctx.pool.connection() as conn, conn.transaction():
        material = await um(conn, "SELECT * FROM material WHERE codigo = ?", (codigo,))
        if material is None:
            raise nao_encontrado("Material")
        proposta = await um(conn, "SELECT * FROM proposta WHERE id = ?", (corpo.proposta_id,))
        if proposta is None or proposta["alvo"] != codigo:
            raise nao_encontrado("Proposta")
        falhas = v16_proposta(proposta["status"], proposta["versao_material"], material["versao"], corpo.versao_material)
        if falhas:
            raise _falhou(falhas, "PROPOSTA_DESATUALIZADA", 409)
        if proposta["exige_fiscal"]:
            raise ErroApi(422, "EXIGE_FISCAL", "Alteração de NCM é decisão do fiscal; a proposta só sinaliza")
        dados, tipo_evento = proposta["dados"], "material.atualizado"
        if proposta["tipo"] == "BLOQUEIO_DUPLICATA":
            ativo = await um(conn, "SELECT * FROM material WHERE codigo = ?", (dados.get("codigo_ativo", ""),))
            falhas = v15_bloqueio(codigo, ativo, material["id_pdm"])
            if falhas:
                raise _falhou(falhas)
            await conn.execute("UPDATE material SET status = 'BLOQUEADO', codigo_ativo = ? WHERE codigo = ?",
                               (ativo["codigo"], codigo))
            tipo_evento = "material.bloqueado"
        elif proposta["tipo"] == "CORRECAO" and dados.get("campo") == "unidade":
            classe = ctx.pdm.classe(material["id_pdm"])
            if classe and dados.get("valor") != classe.unidade_padrao:
                raise ErroApi(422, "VALIDACAO_FALHOU", "Validação falhou",
                              [{"regra": "V-05", "atributo": "UNIDADE", "motivo": f"unidade deve ser {classe.unidade_padrao}"}])
            await conn.execute("UPDATE material SET unidade = ? WHERE codigo = ?", (dados["valor"], codigo))
        elif proposta["tipo"] == "ENRIQUECIMENTO":
            attr = AtributoEspec(atributo=dados["atributo"], valor_original=dados["valor"], valor_normalizado=dados["valor"],
                                 estado="confirmado", obrigatorio=False,
                                 evidencias=[Evidencia.model_validate({**dados["evidencia"], "aprovador": quem.usuario_id})])
            await _gravar_atributos(conn, codigo, [attr], quem.usuario_id)
        else:
            raise ErroApi(422, "PROPOSTA_NAO_APLICAVEL", "Este tipo de proposta não se aplica a um material")
        await conn.execute("UPDATE material SET versao = versao + 1, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE codigo = ?", (codigo,))
        await conn.execute("UPDATE proposta SET status = 'APLICADA', revisor = ?, atualizado_em = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') WHERE id = ?",
                           (quem.usuario_id, proposta["id"]))
        await conn.execute("INSERT INTO proposta_historico (proposta_id, status_de, status_para, autor) VALUES (?, 'APROVADA', 'APLICADA', ?)",
                           (proposta["id"], quem.usuario_id))
        atual = await um(conn, "SELECT * FROM material WHERE codigo = ?", (codigo,))
        atributos = await todos(conn, "SELECT * FROM material_atributo WHERE codigo = ?", (codigo,))
        await evento(conn, tipo_evento, codigo, atual["versao"], dados_material(atual, atributos))
    logger.info("Proposal %s applied to %s by %s", proposta["id"], codigo, quem.usuario_id)
    return {"codigo": codigo, "status": atual["status"], "codigo_ativo": atual["codigo_ativo"], "versao": atual["versao"]}


async def obter(ctx: Contexto, codigo: str) -> dict:
    """Material with attribute states, evidence and links."""
    async with ctx.pool.connection() as conn:
        m = await um(conn, "SELECT codigo, descricao_longa, descricao_longa_original, unidade, ncm, fabricante, "
                           "referencia_fabricante, status, codigo_ativo, id_pdm, pdm_pendente, origem, versao "
                           "FROM material WHERE codigo = ?", (codigo,))
        if m is None:
            raise nao_encontrado("Material")
        m["atributos"] = await todos(conn, "SELECT atributo, valor_original, valor_normalizado, estado, modo "
                                           "FROM material_atributo WHERE codigo = ? ORDER BY atributo", (codigo,))
        m["evidencias"] = await todos(conn, "SELECT atributo, valor, fonte_tipo, fonte_documento, metodo, status, aprovador, "
                                            "aprovado_em FROM evidencia WHERE entidade = 'MATERIAL' AND chave = ? ORDER BY id", (codigo,))
        m["vinculos"] = await todos(conn, "SELECT id, codigo_a, codigo_b, tipo, condicoes, status FROM vinculo_material "
                                          "WHERE codigo_a = ? OR codigo_b = ? ORDER BY id", (codigo, codigo))
    return m
