"""Deterministic validation rules V-01 to V-17 (plan section 8). Never delegated to the LLM.

Each rule is a pure function. ``validar`` runs the rules that apply to a specification and returns
failures, rules that could not be verified, and warnings; the caller logs the whole result.
"""

import logging
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

from cadastro.dominio.especificacao import ESTADOS_COM_VALOR, Especificacao
from cadastro.pdm.modelo import PDM_SOBRESSALENTES, ClassePdm, Pdm
from cadastro.validacao import aplicabilidade

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Falha:
    """A rule that did not pass."""

    regra: str
    motivo: str
    atributo: str | None = None

    def como_dict(self) -> dict[str, str | None]:
        """Serializable form used in API error details and decision records."""
        return {"regra": self.regra, "atributo": self.atributo, "motivo": self.motivo}


@dataclass
class ResultadoValidacao:
    """Outcome of a validation run."""

    falhas: list[Falha] = field(default_factory=list)
    nao_verificadas: list[Falha] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when no rule failed (unverified rules do not fail)."""
        return not self.falhas

    def como_dict(self) -> dict:
        """Serializable form for the decision record."""
        return {
            "ok": self.ok,
            "falhas": [f.como_dict() for f in self.falhas],
            "nao_verificadas": [f.como_dict() for f in self.nao_verificadas],
            "avisos": self.avisos,
        }


@dataclass(frozen=True)
class ContextoValidacao:
    """Facts the pure rules need from outside.

    Attributes:
        ncm_vigente: Returns True/False for a code, or None when the official table is not loaded.
        allowlist: Allowed source domains, or None when the allowlist file is not available.
        na_gravacao: True inside POST/PUT: approval is then required on confirmed values (V-10).
        identidade_ja_ativa: For V-14, whether another ACTIVE material has the same identity.
    """

    ncm_vigente: Callable[[str], bool | None] = lambda _codigo: None
    allowlist: frozenset[str] | None = None
    na_gravacao: bool = False
    identidade_ja_ativa: bool | None = None


# ── Helpers ──────────────────────────────────────────────────────────────────

_NCM = re.compile(r"^\d{4}\.\d{2}\.\d{2}$")
_NUM = r"\d+(,\d+)?"
_POL = r"(\d+\.)?\d+/\d+POL|\d+POL"
# FORMATO text (accents removed, lowercase) prefix → regex for the value. Formats not listed here
# (manufacturer codes, ISO designations, belt profiles…) cannot be checked by a pattern.
_FORMATOS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("numero + mm2", re.compile(rf"^{_NUM}MM2$")),
    ("numero + mm", re.compile(rf"^{_NUM}MM$")),
    ("polegada em fracao + pol", re.compile(rf"^({_POL})$")),
    ("numero + bar", re.compile(rf"^{_NUM}BAR$")),
    ("numero + a", re.compile(rf"^{_NUM}A$")),
    ("numero + w", re.compile(rf"^{_NUM}W$")),
    ("numero + m", re.compile(rf"^{_NUM}M$")),
    ("inteiro", re.compile(r"^\d+$")),
    ("numero do certificado de aprovacao", re.compile(r"^\d{5}$")),
    ("faixa de medicao", re.compile(rf"^0-{_NUM}BAR$")),
    ("rosca metrica: numero + mm", re.compile(rf"^({_NUM}MM|{_POL})$")),
)


def _sem_acento(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c)
    )


def _chave_formato(formato: str | None) -> str:
    return " ".join(_sem_acento(formato or "").lower().split())


def _dominio_permitido(url: str, allowlist: frozenset[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in allowlist)


def substantivo_qualificador(classe: ClassePdm, spec: Especificacao) -> str:
    """Noun + qualifier that opens the standard description (PDM rules 1 and 2).

    Umbrella classes (PDM050, PDM110) and classes with a qualifier list (PDM100) take the noun from
    the specification; the others from the class.
    """
    qual = classe.qualificador or ""
    guarda_chuva = (classe.substantivo or "").startswith("(") or "|" in qual
    if guarda_chuva:
        return (spec.substantivo or classe.substantivo or "").upper()
    return " ".join(p for p in (classe.substantivo, qual) if p).upper()


def descricao_padrao(classe: ClassePdm, spec: Especificacao) -> str:
    """Standard description ``SUBSTANTIVO QUALIFICADOR; ATRIBUTO: VALOR; ...`` in PDM order.

    Only attributes that hold a value are written; missing ones stay explicit in the attribute states.
    """
    partes = [substantivo_qualificador(classe, spec)]
    for a in classe.atributos:
        valor = spec.valor(a.atributo)
        if valor:
            partes.append(f"{a.atributo}: {valor}")
    return _sem_acento("; ".join(partes)).upper()


# ── Rules ────────────────────────────────────────────────────────────────────


def v01_classe(spec: Especificacao, pdm: Pdm) -> list[Falha]:
    """V-01: the NORMAL path has an existing PDM class."""
    if spec.caminho == "NORMAL" and pdm.classe(spec.id_pdm) is None:
        return [Falha("V-01", f"classe PDM inexistente: {spec.id_pdm}")]
    return []


def v02_obrigatorios(spec: Especificacao, classe: ClassePdm) -> tuple[list[Falha], list[str]]:
    """V-02: every mandatory attribute that applies is filled. Returns failures and warnings."""
    falhas, avisos = [], []
    for ap in aplicabilidade.avaliar(classe, spec):
        if ap.aviso:
            avisos.append(f"{ap.atributo.atributo}: {ap.aviso}")
        if ap.exigido:
            a = spec.atributo(ap.atributo.atributo)
            if a is None or not a.tem_valor:
                falhas.append(Falha("V-02", "atributo obrigatório sem valor", ap.atributo.atributo))
    return falhas, avisos


def v03_valores_permitidos(spec: Especificacao, classe: ClassePdm) -> list[Falha]:
    """V-03: a value of a list attribute is exactly one of VALORES_PERMITIDOS."""
    falhas = []
    for a in spec.atributos:
        definicao = classe.atributo(a.atributo)
        if definicao and definicao.valores_permitidos and a.tem_valor:
            if a.valor_normalizado not in definicao.valores_permitidos:
                falhas.append(Falha("V-03", "valor fora de VALORES_PERMITIDOS", a.atributo))
    return falhas


def v04_formato(spec: Especificacao, classe: ClassePdm) -> tuple[list[Falha], list[str]]:
    """V-04: a value of an attribute without a list follows its FORMATO, when it is checkable."""
    falhas, avisos = [], []
    for a in spec.atributos:
        definicao = classe.atributo(a.atributo)
        if not definicao or definicao.valores_permitidos or not a.tem_valor:
            continue
        chave = _chave_formato(definicao.formato)
        padrao = next((p for prefixo, p in _FORMATOS if chave.startswith(prefixo)), None)
        if padrao is None:
            avisos.append(f"{a.atributo}: FORMATO_NAO_VERIFICADO")
        elif not padrao.match(a.valor_normalizado or ""):
            falhas.append(Falha("V-04", f"valor fora do formato: {definicao.formato}", a.atributo))
    return falhas, avisos


def v05_unidade(spec: Especificacao, classe: ClassePdm) -> list[Falha]:
    """V-05: unit equals the class UNIDADE_PADRAO."""
    if spec.unidade != classe.unidade_padrao:
        return [Falha("V-05", f"unidade deve ser {classe.unidade_padrao}", "UNIDADE")]
    return []


def v06_formato_ncm(spec: Especificacao) -> list[Falha]:
    """V-06: NCM written as 0000.00.00."""
    if not spec.ncm or not _NCM.match(spec.ncm):
        return [Falha("V-06", "NCM deve ter o formato 0000.00.00", "NCM")]
    return []


def _ncm_sobressalente(classe: ClassePdm, spec: Especificacao) -> str | None:
    substantivo = (spec.substantivo or "").upper()
    for r in classe.ncm:
        regra = (r.regra or "").upper()
        if regra.startswith("EXCECAO") or regra.startswith("EXCEÇÃO"):
            if substantivo and _sem_acento(regra).endswith(f"SUBSTANTIVO {substantivo}"):
                return r.ncm
    aplicacao = spec.valor("APLICACAO")
    for r in classe.ncm:
        if aplicacao and (r.regra or "").upper() == f"SOBRESSALENTE DE {aplicacao}":
            return r.ncm
    return None


def v07_ncm_classe(spec: Especificacao, classe: ClassePdm) -> tuple[list[Falha], list[str]]:
    """V-07: NCM belongs to the class; for PDM110 it must be the one for the equipment/noun."""
    if not spec.ncm or not classe.ncms:
        return [], []
    if classe.id_pdm == PDM_SOBRESSALENTES:
        esperado = _ncm_sobressalente(classe, spec)
        if esperado and spec.ncm != esperado:
            return [Falha("V-07", f"NCM esperado para o item: {esperado} (decisão do fiscal)", "NCM")], []
    if spec.ncm not in classe.ncms:
        sugestao = ", ".join(sorted(classe.ncms))
        return [Falha("V-07", f"NCM fora da classe; esperado: {sugestao} (decisão do fiscal)", "NCM")], []
    if len(classe.ncms) > 1 and classe.id_pdm != PDM_SOBRESSALENTES:
        return [], ["NCM: REGRA_CONDICIONAL_NAO_VERIFICADA (conferir com o fiscal)"]
    return [], []


def v08_ncm_oficial(spec: Especificacao, ctx: ContextoValidacao) -> tuple[list[Falha], list[Falha]]:
    """V-08: NCM exists and is in force in the official table; unverified while it is not loaded."""
    if not spec.ncm:
        return [], []
    vigente = ctx.ncm_vigente(spec.ncm)
    if vigente is None:
        return [], [Falha("V-08", "tabela NCM oficial não carregada", "NCM")]
    if not vigente:
        return [Falha("V-08", "NCM inexistente ou fora de vigência na tabela oficial", "NCM")], []
    return [], []


def v09_fonte_enriquecido(spec: Especificacao) -> list[Falha]:
    """V-09: every enriched value has evidence with a source document and a method."""
    return [
        Falha("V-09", "valor enriquecido sem fonte registrada", a.atributo)
        for a in spec.atributos
        if a.enriquecido and a.tem_valor
        and not any(e.fonte.documento.strip() and e.metodo for e in a.evidencias)
    ]


def v10_confirmado(spec: Especificacao, ctx: ContextoValidacao) -> list[Falha]:
    """V-10: no confirmed value without evidence; at write time, without an approver either."""
    falhas = []
    for a in spec.atributos:
        if a.estado != "confirmado":
            continue
        if not a.evidencias:
            falhas.append(Falha("V-10", "valor confirmado sem evidência", a.atributo))
        elif ctx.na_gravacao and any(not e.aprovador for e in a.evidencias):
            falhas.append(Falha("V-10", "valor confirmado sem aprovador", a.atributo))
    return falhas


def v11_descricao(spec: Especificacao, classe: ClassePdm) -> list[Falha]:
    """V-11: standard description format: uppercase, no accents, noun first, PDM attribute order."""
    d = spec.descricao_padrao or ""
    if not d:
        return [Falha("V-11", "descrição padrão ausente")]
    if d != d.upper() or d != _sem_acento(d):
        return [Falha("V-11", "descrição deve estar em maiúsculas e sem acento")]
    partes = d.split("; ")
    if partes[0] != substantivo_qualificador(classe, spec):
        return [Falha("V-11", "descrição deve começar pelo substantivo e qualificador da classe")]
    ordem = [a.atributo for a in classe.atributos]
    nomes = [p.split(": ", 1)[0] for p in partes[1:]]
    if any(n not in ordem for n in nomes) or nomes != sorted(nomes, key=ordem.index):
        return [Falha("V-11", "atributos fora da ordem do PDM")]
    return []


def v12_referencia(spec: Especificacao, classe: ClassePdm) -> list[Falha]:
    """V-12: reference classes (PDM100, PDM110) have manufacturer and part number."""
    if not classe.por_referencia:
        return []
    fabricante = spec.valor("FABRICANTE") or (spec.fabricante.normalizado if spec.fabricante else None)
    referencia = spec.valor("REFERENCIA FABRICANTE") or (
        spec.referencia_fabricante.normalizado if spec.referencia_fabricante else None
    )
    falhas = []
    if not fabricante:
        falhas.append(Falha("V-12", "classe por referência exige fabricante", "FABRICANTE"))
    if not referencia:
        falhas.append(Falha("V-12", "classe por referência exige referência", "REFERENCIA FABRICANTE"))
    return falhas


def v13_pdm_pendente(spec: Especificacao, pdm: Pdm, ctx: ContextoValidacao) -> tuple[list[Falha], list[Falha]]:
    """V-13: an item outside the PDM checks only description, unit and NCM (V-06, V-08)."""
    falhas: list[Falha] = []
    d = (spec.descricao_padrao or "").strip()
    if not d or d != " ".join(_sem_acento(d).upper().split()):
        falhas.append(Falha("V-13", "descrição vazia ou não normalizada"))
    if spec.unidade not in pdm.unidades:
        falhas.append(Falha("V-13", "unidade fora da aba UNIDADES", "UNIDADE"))
    f06 = v06_formato_ncm(spec)
    f08, nv08 = ([], []) if f06 else v08_ncm_oficial(spec, ctx)
    return falhas + f06 + f08, nv08


def v14_identidade(ctx: ContextoValidacao) -> list[Falha]:
    """V-14: no other ACTIVE material with the same identity (checked inside the write transaction)."""
    if ctx.identidade_ja_ativa:
        return [Falha("V-14", "já existe material ATIVO com a mesma identidade")]
    return []


def v15_bloqueio(codigo: str, ativo: dict | None, classe_alvo: str | None) -> list[Falha]:
    """V-15: blocking points to an existing, ACTIVE code of the same class, other than itself.

    Args:
        codigo: Code being blocked.
        ativo: Row of the code that stays active, or None if it does not exist.
        classe_alvo: PDM class of the code being blocked.

    Returns:
        Failures.
    """
    if ativo is None:
        return [Falha("V-15", "código ativo inexistente")]
    if ativo["codigo"] == codigo:
        return [Falha("V-15", "um código não pode apontar para si mesmo")]
    if ativo["status"] != "ATIVO":
        return [Falha("V-15", "o código indicado como ativo não está ATIVO")]
    if classe_alvo and ativo.get("id_pdm") and ativo["id_pdm"] != classe_alvo:
        return [Falha("V-15", "o código ativo é de outra classe PDM")]
    return []


def v16_proposta(status: str, versao_proposta: int | None, versao_atual: int, versao_informada: int) -> list[Falha]:
    """V-16: only an APPROVED proposal, made on the current material version, is applied."""
    if status != "APROVADA":
        return [Falha("V-16", "a proposta não está APROVADA")]
    if versao_informada != versao_atual or (versao_proposta is not None and versao_proposta != versao_atual):
        return [Falha("V-16", "o material mudou desde a proposta")]
    return []


def v17_allowlist(spec: Especificacao, ctx: ContextoValidacao) -> list[Falha]:
    """V-17: external sources (URLs) of enriched values are on the domain allowlist."""
    falhas = []
    for a in spec.atributos:
        for e in a.evidencias:
            doc = e.fonte.documento.strip()
            if not doc.lower().startswith(("http://", "https://")):
                continue
            if ctx.allowlist is None:
                falhas.append(Falha("V-17", "allowlist de domínios não carregada", a.atributo))
            elif not _dominio_permitido(doc, ctx.allowlist):
                falhas.append(Falha("V-17", "domínio da fonte fora da allowlist", a.atributo))
    return falhas


# ── Aggregate ────────────────────────────────────────────────────────────────


def validar(spec: Especificacao, pdm: Pdm, ctx: ContextoValidacao) -> ResultadoValidacao:
    """Run every rule that applies to the specification.

    Args:
        spec: Structured request or material to validate.
        pdm: The PDM.
        ctx: External facts (NCM table, allowlist, write-time flags).

    Returns:
        Failures, unverified rules and warnings.
    """
    r = ResultadoValidacao()
    if spec.pdm_pendente or spec.caminho == "FORA_DO_PDM":
        falhas, nv = v13_pdm_pendente(spec, pdm, ctx)
        r.falhas += falhas
        r.nao_verificadas += nv
        r.falhas += v14_identidade(ctx)
        _registrar(spec, r)
        return r
    r.falhas += v01_classe(spec, pdm)
    classe = pdm.classe(spec.id_pdm)
    if classe is not None:
        f02, a02 = v02_obrigatorios(spec, classe)
        f04, a04 = v04_formato(spec, classe)
        f07, a07 = v07_ncm_classe(spec, classe)
        r.falhas += f02 + v03_valores_permitidos(spec, classe) + f04 + v05_unidade(spec, classe)
        r.falhas += v06_formato_ncm(spec) + f07 + v11_descricao(spec, classe) + v12_referencia(spec, classe)
        r.avisos += a02 + a04 + a07
    f08, nv08 = v08_ncm_oficial(spec, ctx)
    r.falhas += f08 + v09_fonte_enriquecido(spec) + v10_confirmado(spec, ctx)
    r.falhas += v14_identidade(ctx) + v17_allowlist(spec, ctx)
    r.nao_verificadas += nv08
    _registrar(spec, r)
    return r


def _registrar(spec: Especificacao, r: ResultadoValidacao) -> None:
    logger.info(
        "Validation of %s: %d failures, %d unverified (%s), %d warnings",
        spec.pedido_id,
        len(r.falhas),
        len(r.nao_verificadas),
        ", ".join(f.regra for f in r.nao_verificadas) or "-",
        len(r.avisos),
    )


__all__ = [
    "ESTADOS_COM_VALOR",
    "ContextoValidacao",
    "Falha",
    "ResultadoValidacao",
    "descricao_padrao",
    "validar",
]
