"""Orchestrator of the CADASTRO pipeline (plan section 6).

Fixed stage sequence, chosen right after CLASSIFICA:
- NORMAL: Schema PDM → Busca exemplos → Extrai JSON → Normaliza → Enriquece → Busca similares →
  Decide → Validação (pre-check);
- FORA_DO_PDM: Normaliza → Busca similares (base + open requests) → Decide → "sem PDM" queue;
- SERVICO: stops and returns to the requester.
Nothing is written to the master data here: a material is created or changed only by the
cadastrista through ``POST``/``PUT /v1/materiais``.
"""

import json
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from cadastro.dominio.especificacao import Especificacao, Evidencia, Transformacao
from cadastro.etapas.classifica import FORA_DO_PDM, SERVICO, ResultadoClassificacao, classificar
from cadastro.etapas.decide import Candidato, Decisao, ValorCandidato, decidir
from cadastro.etapas.extrai import extrair
from cadastro.etapas.normaliza import normalizar
from cadastro.etapas.pergunta import gerar_pergunta, reescrever
from cadastro.llm.cliente import ClienteLLM
from cadastro.normaliza.classe import HeuristicaClasse
from cadastro.normaliza.texto import normalize_text
from cadastro.pdm.modelo import PDM_SOBRESSALENTES, ClassePdm, Pdm
from cadastro.portas import Portas
from cadastro.portas.modelos import RequisicaoBusca, RequisicaoEnriquecimento, RequisicaoExemplos
from cadastro.settings import Settings
from cadastro.store.eventos import SQL_INSERIR_EVENTO, parametros_evento
from cadastro.validacao.aplicabilidade import avaliar
from cadastro.validacao.regras import ContextoValidacao, descricao_padrao, validar

logger = logging.getLogger(__name__)

FILA_POSSIVEL_DUPLICATA = "POSSIVEL_DUPLICATA"
FILA_ITEM_NOVO = "ITEM_NOVO"
FILA_SEM_PDM = "SEM_PDM"
FILA_FALHA_TECNICA = "FALHA_TECNICA"
FILA_INFORMACAO_INSUFICIENTE = "INFORMACAO_INSUFICIENTE"
FILAS = (FILA_POSSIVEL_DUPLICATA, FILA_ITEM_NOVO, FILA_SEM_PDM, FILA_FALHA_TECNICA, FILA_INFORMACAO_INSUFICIENTE)

MENSAGEM_SERVICO = "Este pedido é de serviço, não de material; não segue para o cadastro de materiais."

# Evaluation keys reserved for the final assessment never appear as prompt examples (plan REQ-5).
CHAVES_RESERVADAS_AVALIACAO: list[str] = []


class FalhaEtapa(RuntimeError):
    """A stage could not produce a usable result; the request goes to the technical-failure queue."""

    def __init__(self, etapa: str, codigo: str) -> None:
        """Build the error.

        Args:
            etapa: Stage name.
            codigo: Stable error code stored with the step.
        """
        super().__init__(f"{etapa}: {codigo}")
        self.etapa = etapa
        self.codigo = codigo


@dataclass
class Contexto:
    """Everything the pipeline needs, built once per process."""

    pool: AsyncConnectionPool
    settings: Settings
    pdm: Pdm
    heuristica: HeuristicaClasse
    llm: ClienteLLM
    portas: Portas
    allowlist: frozenset[str] | None


# ── Persistence helpers ─────────────────────────────────────────────────────


async def _um(conn: AsyncConnection, sql: str, params: tuple = ()) -> dict | None:
    return await (await conn.execute(sql, params)).fetchone()


async def _registrar_etapa(
    ctx: Contexto, pedido_id: str, rodada: int, etapa: str, status: str, inicio: float,
    saida: Any = None, erro: str | None = None, traceparent: str | None = None,
) -> None:
    async with ctx.pool.connection() as conn:
        tentativa = (await _um(
            conn, "SELECT count(*) AS n FROM execucao_etapa WHERE pedido_id = %s AND rodada = %s AND etapa = %s",
            (pedido_id, rodada, etapa),
        ))["n"] + 1
        await conn.execute(
            "INSERT INTO execucao_etapa (pedido_id, rodada, etapa, tentativa, status, saida, erro_codigo, "
            "duracao_ms, traceparent) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)",
            (pedido_id, rodada, etapa, tentativa, status,
             json.dumps(saida, ensure_ascii=False, default=str) if saida is not None else None,
             erro, int((time.monotonic() - inicio) * 1000), traceparent),
        )


async def _saida_anterior(ctx: Contexto, pedido_id: str, rodada: int, etapa: str) -> Any | None:
    """Stored output of a stage already completed in this round (resume after a restart)."""
    async with ctx.pool.connection() as conn:
        linha = await _um(
            conn,
            "SELECT saida FROM execucao_etapa WHERE pedido_id = %s AND rodada = %s AND etapa = %s "
            "AND status = 'OK' ORDER BY id DESC LIMIT 1",
            (pedido_id, rodada, etapa),
        )
    return linha["saida"] if linha else None


async def _encerrar(
    ctx: Contexto, pedido: dict, status: str, *, fila: str | None = None, caminho: str | None = None,
    id_pdm: str | None = None, saida: str | None = None, codigo: str | None = None,
    item_fora_pdm_id: int | None = None, decisao: dict | None = None,
) -> str:
    async with ctx.pool.connection() as conn, conn.transaction():
        await conn.execute(
            "UPDATE pedido SET status = %s, fila = %s, caminho = COALESCE(%s, caminho), id_pdm = %s, "
            "saida = %s, codigo_material = %s, item_fora_pdm_id = COALESCE(%s, item_fora_pdm_id), "
            "bloqueado_ate = NULL, versao = versao + 1, atualizado_em = now() WHERE id = %s",
            (status, fila, caminho, id_pdm, saida, codigo, item_fora_pdm_id, pedido["id"]),
        )
        if decisao is not None:
            await conn.execute(
                "INSERT INTO decisao (pedido_id, rodada, saida, especificacao, comparacoes, validacao, pergunta, "
                "responsavel) VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, 'sistema')",
                (pedido["id"], pedido["rodada"], decisao["saida"],
                 json.dumps(decisao.get("especificacao"), ensure_ascii=False, default=str),
                 json.dumps(decisao.get("comparacoes"), ensure_ascii=False, default=str),
                 json.dumps(decisao.get("validacao"), ensure_ascii=False, default=str),
                 decisao.get("pergunta")),
            )
    logger.info("Request %s finished round %d: %s/%s", pedido["id"], pedido["rodada"], status, fila or saida)
    return status


# ── Stages ──────────────────────────────────────────────────────────────────


def _texto_com_respostas(pedido: dict, respostas: list[dict]) -> str:
    """Original text plus every answer, so each round keeps the full context (ITERA)."""
    partes = [pedido["texto_original"]]
    partes += [f"Complemento do solicitante: {r['resposta']}" for r in respostas if r.get("resposta")]
    return "\n".join(partes)


async def _produto_do_anexo(ctx: Contexto, pedido_id: str) -> str | None:
    async with ctx.pool.connection() as conn:
        linha = await _um(
            conn, "SELECT valor_original FROM pedido_anexo_campo WHERE pedido_id = %s AND chave = 'PRODUTO' LIMIT 1",
            (pedido_id,),
        )
    return linha["valor_original"] if linha else None


async def _classificar(ctx: Contexto, pedido: dict, texto: str, tp: str | None) -> ResultadoClassificacao:
    anterior = await _saida_anterior(ctx, pedido["id"], pedido["rodada"], "classifica")
    if anterior:
        return ResultadoClassificacao(**anterior)
    inicio = time.monotonic()
    r = await classificar(
        texto, await _produto_do_anexo(ctx, pedido["id"]), None, ctx.pdm, ctx.heuristica, ctx.llm,
        ctx.settings.cadastro_llm_model_classifica,
    )
    if r.resultado is None:
        await _registrar_etapa(ctx, pedido["id"], pedido["rodada"], "classifica", "FALHA", inicio, erro="SEM_CLASSIFICACAO", traceparent=tp)
        raise FalhaEtapa("classifica", "SEM_CLASSIFICACAO")
    await _registrar_etapa(ctx, pedido["id"], pedido["rodada"], "classifica", "OK", inicio, asdict(r), traceparent=tp)
    async with ctx.pool.connection() as conn:
        await conn.execute(
            "INSERT INTO classificacao (entidade, chave, resultado, camada, regra, candidatos, modelo) "
            "VALUES ('PEDIDO', %s, %s, %s, %s, %s, %s)",
            (pedido["id"], r.resultado, r.camada, r.regra, r.candidatos, r.modelo),
        )
    return r


def _ncm_sugerido(classe: ClassePdm, spec: Especificacao) -> str | None:
    """NCM from the PDM when it is determined by the class (source 2 of ENRIQUECE); never a guess."""
    if len(classe.ncms) == 1:
        return next(iter(classe.ncms))
    if classe.id_pdm == PDM_SOBRESSALENTES:
        aplicacao = spec.valor("APLICACAO")
        for r in classe.ncm:
            if aplicacao and (r.regra or "").upper() == f"SOBRESSALENTE DE {aplicacao}":
                return r.ncm
    return None


def _precisa_enriquecer(classe: ClassePdm, spec: Especificacao) -> list[str]:
    """Missing mandatory attributes, when the request has a manufacturer + code or a standardized reference."""
    faltantes = [
        ap.atributo.atributo for ap in avaliar(classe, spec)
        if ap.exigido and not (spec.atributo(ap.atributo.atributo) and spec.atributo(ap.atributo.atributo).tem_valor)
    ]
    tem_fabricante_codigo = bool(spec.fabricante and spec.fabricante.normalizado
                                and spec.referencia_fabricante and spec.referencia_fabricante.normalizado)
    referencia_padronizada = bool(spec.valor("REFERENCIA") or spec.valor("NORMA"))
    return faltantes if faltantes and (tem_fabricante_codigo or referencia_padronizada) else []


async def _enriquecer(ctx: Contexto, classe: ClassePdm, spec: Especificacao, tp: str | None) -> Especificacao:
    faltantes = _precisa_enriquecer(classe, spec)
    if not faltantes:
        return spec
    req = RequisicaoEnriquecimento(
        pedido_id=spec.pedido_id, id_pdm=classe.id_pdm,
        fabricante=spec.fabricante.normalizado if spec.fabricante else None,
        referencia_fabricante=(spec.referencia_fabricante.normalizado if spec.referencia_fabricante else None)
        or spec.valor("REFERENCIA") or spec.valor("NORMA"),
        atributos_faltantes=faltantes,
        valores_permitidos={a: list(d.valores_permitidos) for a in faltantes
                            if (d := classe.atributo(a)) and d.valores_permitidos},
    )
    resposta = await ctx.portas.enriquecimento.enriquecer(req, tp)
    novo = spec.model_copy(deep=True)
    for r in resposta.resultados:
        alvo = novo.atributo(r.atributo)
        if alvo and not alvo.tem_valor and r.motivo_rejeicao == 'FONTES_CONFLITANTES':
            alvo.estado = 'conflitante'
        if r.status != "ACEITO" or alvo is None or alvo.tem_valor or r.atributo not in faltantes:
            continue
        alvo.valor_original, alvo.valor_normalizado = r.valor_original or r.valor, r.valor
        alvo.estado, alvo.enriquecido = "proposto_aguardando_validacao", True
        alvo.modo = 'inferido_de_norma' if r.metodo == 'inferido_de_norma' else 'extraido'
        alvo.evidencias = [Evidencia(fonte=r.fonte, metodo=r.metodo, valor_original=r.valor_original)]
        if alvo.valor_original != r.valor:
            novo.transformacoes.append(Transformacao(campo=alvo.atributo,
                original=alvo.valor_original, normalizado=r.valor,
                regra='ENRIQUECIMENTO: caixa normalizada com valor literal verificado na fonte'))
    rodada = await _pedido_rodada(ctx, spec.pedido_id)
    if rodada is not None:
        registro = resposta.model_dump(mode='json')
        audit = getattr(ctx.portas.enriquecimento, 'auditoria_ultima', lambda: None)()
        if audit:
            registro['auditoria'] = audit
        await _registrar_etapa(ctx, spec.pedido_id, rodada, 'fontes_enriquecimento', 'OK',
            time.monotonic(), registro, traceparent=tp)
    return novo


async def _pedido_rodada(ctx: Contexto, pedido_id: str) -> int | None:
    async with ctx.pool.connection() as conn:
        row = await _um(conn, 'SELECT rodada FROM pedido WHERE id = %s', (pedido_id,))
    return row['rodada'] if row else None


async def _candidatos(ctx: Contexto, spec: Especificacao, classe: ClassePdm, resposta) -> list[Candidato]:
    """Read the candidates' attributes from this service's database (the index is only a copy)."""
    chaves = [c.chave for c in resposta.candidatos if c.tipo_registro == "MATERIAL"]
    if not chaves:
        return []
    async with ctx.pool.connection() as conn:
        materiais = await (await conn.execute(
            "SELECT codigo, id_pdm, status, fabricante, referencia_fabricante, descricao_longa_original, "
            "descricao_longa FROM material WHERE codigo = ANY(%s)", (chaves,),
        )).fetchall()
        attrs = await (await conn.execute(
            "SELECT codigo, atributo, valor_normalizado, estado FROM material_atributo WHERE codigo = ANY(%s)", (chaves,),
        )).fetchall()
    por_codigo: dict[str, dict[str, ValorCandidato]] = {}
    for a in attrs:
        por_codigo.setdefault(a["codigo"], {})[a["atributo"]] = ValorCandidato(a["valor_normalizado"], a["estado"])
    score = {c.chave: c for c in resposta.candidatos}
    candidatos = []
    extrair_max = ctx.settings.cadastro_candidatos_extrair_max
    for m in sorted(materiais, key=lambda m: score[m["codigo"]].score, reverse=True):
        atributos = por_codigo.get(m["codigo"], {})
        if not atributos and m["id_pdm"] == classe.id_pdm and extrair_max > 0:
            extrair_max -= 1
            atributos = await _atributos_do_legado(ctx, m, classe)
        candidatos.append(Candidato(
            chave=m["codigo"], id_pdm=m["id_pdm"], status=m["status"], atributos=atributos,
            fabricante=m["fabricante"], referencia_fabricante=m["referencia_fabricante"],
            score=score[m["codigo"]].score, tipos_match=list(score[m["codigo"]].tipos_match),
        ))
    # S3 is optional. Hydrate missing keys from the verified publication, never from vector text.
    repository = getattr(ctx.portas.busca, 'repository', None)
    if repository is not None and repository.s3 is not None:
        known = {m['codigo'] for m in materiais}
        for m in await repository.materiais():
            if m['codigo'] in chaves and m['codigo'] not in known:
                candidatos.append(Candidato(chave=m['codigo'], id_pdm=m.get('id_pdm'),
                    status=m['status'], fabricante=m.get('fabricante'),
                    referencia_fabricante=m.get('referencia_fabricante'),
                    atributos={name: ValorCandidato(a.get('valor_normalizado'), a['estado'])
                               for name, a in m.get('atributos', {}).items()},
                    score=score[m['codigo']].score, tipos_match=list(score[m['codigo']].tipos_match)))
    return candidatos


async def _atributos_do_legado(ctx: Contexto, material: dict, classe: ClassePdm) -> dict[str, ValorCandidato]:
    """Extract and keep the attributes of a legacy candidate from its own description (plan D24)."""
    descricao = material["descricao_longa_original"] or material["descricao_longa"] or ""
    extraido = await extrair(
        material["codigo"], descricao, None, classe, None, [], ctx.llm,
        ctx.settings.cadastro_llm_model_extrai, fonte_texto="BASE",
    )
    if extraido is None:
        return {}
    spec = normalizar(extraido[0])
    async with ctx.pool.connection() as conn, conn.transaction():
        for a in spec.atributos:
            await conn.execute(
                "INSERT INTO material_atributo (codigo, atributo, valor_original, valor_normalizado, estado, modo) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (material["codigo"], a.atributo, a.valor_original, a.valor_normalizado, a.estado, a.modo),
            )
            for e in a.evidencias:
                await conn.execute(
                    "INSERT INTO evidencia (entidade, chave, atributo, valor, valor_original, fonte_tipo, "
                    "fonte_documento, metodo, status) VALUES ('MATERIAL', %s, %s, %s, %s, %s, %s, %s, 'PROPOSTO')",
                    (material["codigo"], a.atributo, a.valor_normalizado, e.valor_original, e.fonte.tipo,
                     e.fonte.documento, e.metodo),
                )
    return {a.atributo: ValorCandidato(a.valor_normalizado, a.estado) for a in spec.atributos}


async def _ncm_vigente(ctx: Contexto, ncm: str | None) -> bool | None:
    async with ctx.pool.connection() as conn:
        if not (await _um(conn, "SELECT EXISTS (SELECT 1 FROM ncm_oficial) AS carregada"))["carregada"]:
            return None
        if not ncm:
            return False
        linha = await _um(
            conn, "SELECT 1 AS ok FROM ncm_oficial WHERE codigo = %s AND (fim_vigencia IS NULL OR fim_vigencia >= current_date)",
            (ncm,),
        )
    return linha is not None


# ── Paths ───────────────────────────────────────────────────────────────────


async def _caminho_normal(ctx: Contexto, pedido: dict, texto: str, cls: ResultadoClassificacao, tp: str | None) -> str:
    classe = ctx.pdm.classe(cls.id_pdm)
    if classe is None:
        raise FalhaEtapa("schema_pdm", "CLASSE_SEM_SCHEMA")
    pid, rodada = pedido["id"], pedido["rodada"]

    inicio = time.monotonic()
    exemplos = await ctx.portas.busca.exemplos(
        RequisicaoExemplos(id_pdm=classe.id_pdm, texto_normalizado=normalize_text(texto)[0] or "",
                           excluir_chaves=CHAVES_RESERVADAS_AVALIACAO), tp)
    await _registrar_etapa(ctx, pid, rodada, "busca_exemplos", "OK", inicio, {"exemplos": len(exemplos)}, traceparent=tp)

    anterior = await _saida_anterior(ctx, pid, rodada, "extrai_json")
    inicio = time.monotonic()
    if anterior:
        spec, avisos = Especificacao.model_validate(anterior["especificacao"]), anterior["avisos"]
    else:
        extraido = await extrair(pid, texto, pedido["anexo_conteudo"], classe, cls.substantivo, exemplos, ctx.llm,
                                 ctx.settings.cadastro_llm_model_extrai)
        if extraido is None:
            await _registrar_etapa(ctx, pid, rodada, "extrai_json", "FALHA", inicio, erro="SEM_EXTRACAO", traceparent=tp)
            raise FalhaEtapa("extrai_json", "SEM_EXTRACAO")
        spec, avisos = extraido
        await _registrar_etapa(ctx, pid, rodada, "extrai_json", "OK", inicio,
                               {"especificacao": spec.model_dump(mode="json"), "avisos": avisos}, traceparent=tp)

    inicio = time.monotonic()
    spec = normalizar(spec)
    await _registrar_etapa(ctx, pid, rodada, "normaliza", "OK", inicio, {"transformacoes": len(spec.transformacoes)}, traceparent=tp)

    inicio = time.monotonic()
    spec = await _enriquecer(ctx, classe, spec, tp)
    await _registrar_etapa(ctx, pid, rodada, "enriquece", "OK", inicio,
                           {"enriquecidos": [a.atributo for a in spec.atributos if a.enriquecido]}, traceparent=tp)
    spec.ncm = spec.ncm or _ncm_sugerido(classe, spec)
    spec.descricao_padrao = descricao_padrao(classe, spec)

    inicio = time.monotonic()
    resposta = await ctx.portas.busca.similares(RequisicaoBusca(especificacao=spec, escopo=["BASE"]), tp)
    candidatos = await _candidatos(ctx, spec, classe, resposta)
    await _registrar_etapa(ctx, pid, rodada, "busca_similares", "OK", inicio,
                           {"busca_completa": resposta.busca_completa, "candidatos": [c.chave for c in candidatos]}, traceparent=tp)

    decisao = decidir(spec, classe, candidatos, resposta.busca_completa)
    vigente = await _ncm_vigente(ctx, spec.ncm)
    validacao = validar(spec, ctx.pdm, ContextoValidacao(ncm_vigente=lambda _c: vigente, allowlist=ctx.allowlist))
    registro = {"saida": decisao.saida, "especificacao": spec.model_dump(mode="json"),
                "comparacoes": {**decisao.como_dict(), "avisos_extracao": avisos}, "validacao": validacao.como_dict()}
    return await _aplicar_decisao(ctx, pedido, classe, spec, decisao, registro)


async def _aplicar_decisao(ctx: Contexto, pedido: dict, classe: ClassePdm, spec: Especificacao,
                           decisao: Decisao, registro: dict) -> str:
    comum = {"caminho": "NORMAL", "id_pdm": classe.id_pdm, "saida": decisao.saida, "decisao": registro}
    if decisao.saida == "FALTA_INFORMACAO":
        pergunta = gerar_pergunta(spec, classe, decisao.faltantes)
        registro["pergunta"] = await reescrever(ctx.llm, ctx.settings.cadastro_llm_model_pergunta, pergunta, decisao.faltantes)
        return await _encerrar(ctx, pedido, "AGUARDANDO_SOLICITANTE", **comum)
    if decisao.saida == "JA_EXISTE":
        return await _encerrar(ctx, pedido, "CONCLUIDO", codigo=decisao.codigo, **comum)
    fila = FILA_ITEM_NOVO if decisao.saida == "ITEM_NOVO" else FILA_POSSIVEL_DUPLICATA
    return await _encerrar(ctx, pedido, "NA_FILA_CADASTRISTA", fila=fila, **comum)


async def _caminho_fora_do_pdm(ctx: Contexto, pedido: dict, texto: str, cls: ResultadoClassificacao, tp: str | None) -> str:
    pid, rodada = pedido["id"], pedido["rodada"]
    inicio = time.monotonic()
    spec = normalizar(Especificacao(
        pedido_id=pid, caminho="FORA_DO_PDM", familia_fora_pdm=cls.familia_fora_pdm,
        texto_original=texto, texto_normalizado=normalize_text(texto)[0] or "",
    ))
    await _registrar_etapa(ctx, pid, rodada, "normaliza", "OK", inicio, {"texto": spec.texto_normalizado}, traceparent=tp)
    inicio = time.monotonic()
    resposta = await ctx.portas.busca.similares(
        RequisicaoBusca(especificacao=spec, escopo=["BASE", "PEDIDOS_ABERTOS"]), tp)
    await _registrar_etapa(ctx, pid, rodada, "busca_similares", "OK", inicio,
                           resposta.model_dump(mode="json"), traceparent=tp)
    decisao = decidir(spec, None, [], resposta.busca_completa)
    item_id = await _item_fora_pdm(ctx, spec, resposta)
    registro = {"saida": decisao.saida, "especificacao": spec.model_dump(mode="json"),
                "comparacoes": {"similares": [c.model_dump(mode="json") for c in resposta.candidatos],
                                "busca_completa": resposta.busca_completa, "item_fora_pdm": item_id}}
    status = await _encerrar(ctx, pedido, "NA_FILA_CADASTRISTA", fila=FILA_SEM_PDM, caminho="FORA_DO_PDM",
                             saida=decisao.saida, item_fora_pdm_id=item_id, decisao=registro)
    async with ctx.pool.connection() as conn:
        await conn.execute(SQL_INSERIR_EVENTO, parametros_evento("pedido.aberto", pid, pedido["versao"] + 1, {
            "status": "NA_FILA_CADASTRISTA", "texto_normalizado": spec.texto_normalizado,
            "familia_fora_pdm": spec.familia_fora_pdm, "atributos": [],
        }))
    await _talvez_propor_classe(ctx, spec.familia_fora_pdm)
    return status


async def _item_fora_pdm(ctx: Contexto, spec: Especificacao, resposta) -> int:
    """Join the distinct out-of-PDM item of an identical open request, or open a new one (plan D11)."""
    iguais = [c.chave for c in resposta.candidatos if c.tipo_registro == "PEDIDO" and "EXATA_TEXTO" in c.tipos_match]
    async with ctx.pool.connection() as conn, conn.transaction():
        if iguais:
            linha = await _um(conn, "SELECT item_fora_pdm_id FROM pedido WHERE id = ANY(%s) AND item_fora_pdm_id IS NOT NULL "
                                    "ORDER BY criado_em LIMIT 1", (iguais,))
            if linha:
                return linha["item_fora_pdm_id"]
        linha = await _um(conn, "INSERT INTO item_fora_pdm (familia, texto_referencia) VALUES (%s, %s) RETURNING id",
                          (spec.familia_fora_pdm or "SEM FAMILIA", spec.texto_normalizado))
        return linha["id"]


async def _talvez_propor_classe(ctx: Contexto, familia: str | None) -> None:
    """Suggest a new PDM class when a family reaches N distinct items (not requests)."""
    if not familia:
        return
    async with ctx.pool.connection() as conn, conn.transaction():
        total = (await _um(conn, "SELECT count(*) AS n FROM item_fora_pdm WHERE familia = %s", (familia,)))["n"]
        if total < ctx.settings.fora_do_pdm_limiar_n:
            return
        existe = await _um(conn, "SELECT 1 AS ok FROM proposta WHERE tipo = 'CLASSE_NOVA_PDM' AND alvo = %s "
                                 "AND status IN ('SUGERIDA', 'APROVADA')", (familia,))
        if existe:
            return
        linha = await _um(conn, "INSERT INTO proposta (tipo, origem, alvo, dados, status) VALUES "
                                "('CLASSE_NOVA_PDM', 'CADASTRO', %s, %s::jsonb, 'SUGERIDA') RETURNING id",
                          (familia, json.dumps({"familia": familia, "itens_distintos": total})))
        await conn.execute("INSERT INTO proposta_historico (proposta_id, status_para, autor) VALUES (%s, 'SUGERIDA', 'sistema')",
                           (linha["id"],))
    logger.info("Suggested a new PDM class for family %s (%d distinct items)", familia, total)


# ── Entry point ─────────────────────────────────────────────────────────────


async def processar_pedido(ctx: Contexto, pedido_id: str, traceparent: str | None = None) -> str:
    """Run one round of the pipeline for a claimed request.

    Args:
        ctx: Pipeline context.
        pedido_id: Request id (already marked EM_PROCESSAMENTO by the worker).
        traceparent: Correlation id to propagate.

    Returns:
        The final status of the round.
    """
    async with ctx.pool.connection() as conn:
        pedido = await _um(conn, "SELECT * FROM pedido WHERE id = %s", (pedido_id,))
        respostas = await (await conn.execute(
            "SELECT * FROM pedido_resposta WHERE pedido_id = %s ORDER BY id", (pedido_id,))).fetchall()
    if pedido is None:
        logger.error("Request %s vanished before processing", pedido_id)
        return "INEXISTENTE"
    try:
        if respostas and respostas[-1]["nao_sei"] and respostas[-1]["rodada"] == pedido["rodada"]:
            # "Não sei" ends the loop with the requester: a person continues from here.
            return await _encerrar(ctx, pedido, "NA_FILA_CADASTRISTA", fila=FILA_INFORMACAO_INSUFICIENTE,
                                   id_pdm=pedido["id_pdm"], saida="FALTA_INFORMACAO")
        texto = _texto_com_respostas(pedido, respostas)
        cls = await _classificar(ctx, pedido, texto, traceparent)
        if cls.resultado == SERVICO:
            return await _encerrar(ctx, pedido, "DEVOLVIDO", caminho="SERVICO", saida="SERVICO",
                                   decisao={"saida": "SERVICO", "pergunta": MENSAGEM_SERVICO})
        if cls.resultado == FORA_DO_PDM:
            return await _caminho_fora_do_pdm(ctx, pedido, texto, cls, traceparent)
        return await _caminho_normal(ctx, pedido, texto, cls, traceparent)
    except FalhaEtapa as e:
        logger.error("Request %s failed at %s: %s", pedido_id, e.etapa, e.codigo)
    except Exception as e:  # noqa: BLE001 - any bug must park the request for a person, never lose it
        logger.error("Unexpected error processing %s: %s", pedido_id, e, exc_info=e)
    return await _encerrar(ctx, pedido, "NA_FILA_CADASTRISTA", fila=FILA_FALHA_TECNICA, id_pdm=pedido["id_pdm"])
