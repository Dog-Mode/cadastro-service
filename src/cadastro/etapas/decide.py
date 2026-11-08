"""DECIDE: compare the request with each candidate, attribute by attribute (plan REQ-10 to REQ-15).

Similarity only found the candidates; identity is decided here, on the decisive attributes of the
PDM. Precision beats coverage: an absent value never confirms nor denies, an incomplete record never
bridges two others, and an enriched value still awaiting validation never confirms identity.
"""

import logging
from dataclasses import asdict, dataclass, field
from typing import Literal

from cadastro.dominio.especificacao import Especificacao
from cadastro.pdm.modelo import ClassePdm
from cadastro.validacao.aplicabilidade import atributos_decisivos

logger = logging.getLogger(__name__)

Saida = Literal["FALTA_INFORMACAO", "JA_EXISTE", "POSSIVEL_DUPLICATA", "ITEM_NOVO", "FORA_DO_PDM"]
ResultadoAtributo = Literal["IGUAL", "DIFERENTE", "AUSENTE_NO_CANDIDATO", "PROPOSTO"]
Julgamento = Literal["MESMO", "DIFERENTE", "INSUFICIENTE"]

_PROPOSTO = "proposto_aguardando_validacao"
_COM_VALOR = frozenset({"confirmado", _PROPOSTO})


@dataclass(frozen=True)
class ValorCandidato:
    """Value and state of one attribute of a candidate material."""

    valor: str | None
    estado: str


@dataclass
class Candidato:
    """A candidate returned by the search, with its attributes read from this service's database."""

    chave: str
    tipo_registro: Literal["MATERIAL", "PEDIDO"] = "MATERIAL"
    id_pdm: str | None = None
    status: str = "ATIVO"
    atributos: dict[str, ValorCandidato] = field(default_factory=dict)
    fabricante: str | None = None
    referencia_fabricante: str | None = None
    score: float = 0.0
    tipos_match: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ComparacaoAtributo:
    """One decisive attribute, side by side."""

    atributo: str
    valor_pedido: str | None
    valor_candidato: str | None
    resultado: ResultadoAtributo


@dataclass
class ComparacaoCandidato:
    """Judgement on one candidate."""

    chave: str
    julgamento: Julgamento
    motivo: str
    atributos: list[ComparacaoAtributo] = field(default_factory=list)
    score: float = 0.0


@dataclass
class Decisao:
    """Output of DECIDE."""

    saida: Saida
    motivo: str
    codigo: str | None = None
    faltantes: list[str] = field(default_factory=list)
    comparacoes: list[ComparacaoCandidato] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    def como_dict(self) -> dict:
        """Serializable form stored with the decision."""
        return asdict(self)


def _valor_pedido(spec: Especificacao, atributo: str) -> tuple[str | None, bool]:
    """Value of a decisive attribute in the request and whether it is still a proposal."""
    a = spec.atributo(atributo)
    if a and a.tem_valor:
        return a.valor_normalizado, a.estado == _PROPOSTO
    if atributo == "FABRICANTE" and spec.fabricante and spec.fabricante.normalizado:
        return spec.fabricante.normalizado, False
    ref = spec.referencia_fabricante
    if atributo == "REFERENCIA FABRICANTE" and ref and ref.normalizado:
        return ref.normalizado, False
    return None, False


def _valor_candidato(c: Candidato, atributo: str) -> tuple[str | None, bool]:
    v = c.atributos.get(atributo)
    if v and v.estado in _COM_VALOR and v.valor:
        return v.valor, v.estado == _PROPOSTO
    if atributo == "FABRICANTE" and c.fabricante:
        return c.fabricante, False
    if atributo == "REFERENCIA FABRICANTE" and c.referencia_fabricante:
        return c.referencia_fabricante, False
    return None, False


def comparar(spec: Especificacao, decisivos: list[str], c: Candidato) -> ComparacaoCandidato:
    """Judge one candidate against the request on the decisive attributes.

    Args:
        spec: Structured request.
        decisivos: Decisive attributes of the class for this item.
        c: The candidate.

    Returns:
        MESMO only when every decisive attribute is equal and none rests on a proposal; DIFERENTE
        when any decisive attribute differs or the class differs; INSUFICIENTE otherwise.
    """
    if c.id_pdm and spec.id_pdm and c.id_pdm != spec.id_pdm:
        return ComparacaoCandidato(c.chave, "DIFERENTE", f"classe diferente ({c.id_pdm})", score=c.score)
    linhas: list[ComparacaoAtributo] = []
    for nome in decisivos:
        vp, prop_p = _valor_pedido(spec, nome)
        vc, prop_c = _valor_candidato(c, nome)
        if vc is None:
            resultado: ResultadoAtributo = "AUSENTE_NO_CANDIDATO"
        elif vp != vc:
            resultado = "DIFERENTE"
        elif prop_p or prop_c:
            resultado = "PROPOSTO"
        else:
            resultado = "IGUAL"
        linhas.append(ComparacaoAtributo(nome, vp, vc, resultado))
    resultados = {lin.resultado for lin in linhas}
    if "DIFERENTE" in resultados:
        nomes = ", ".join(lin.atributo for lin in linhas if lin.resultado == "DIFERENTE")
        return ComparacaoCandidato(c.chave, "DIFERENTE", f"diverge em {nomes}", linhas, c.score)
    if linhas and resultados == {"IGUAL"}:
        return ComparacaoCandidato(
            c.chave, "MESMO", "todos os atributos decisivos coincidem", linhas, c.score
        )
    motivos = []
    if "AUSENTE_NO_CANDIDATO" in resultados:
        ausentes = ", ".join(lin.atributo for lin in linhas if lin.resultado == "AUSENTE_NO_CANDIDATO")
        motivos.append(f"candidato sem {ausentes}")
    if "PROPOSTO" in resultados:
        motivos.append("coincidência depende de valor proposto, aguardando validação")
    motivo = "; ".join(motivos) or "sem atributos decisivos"
    return ComparacaoCandidato(c.chave, "INSUFICIENTE", motivo, linhas, c.score)


def decidir(
    spec: Especificacao,
    classe: ClassePdm | None,
    candidatos: list[Candidato],
    busca_completa: bool,
) -> Decisao:
    """Pick exactly one output for the request.

    Args:
        spec: Structured, normalized request.
        classe: Its PDM class (None on the FORA_DO_PDM path).
        candidatos: Candidates from the search, with attributes from this service's database.
        busca_completa: False when a search mode failed; ITEM_NOVO is then never returned.

    Returns:
        The decision with the side-by-side comparison of every candidate.
    """
    if spec.caminho == "FORA_DO_PDM" or classe is None:
        return Decisao("FORA_DO_PDM", "item fora do PDM: vai para a fila da cadastrista")
    decisivos = atributos_decisivos(classe, spec)
    faltantes = [n for n in decisivos if _valor_pedido(spec, n)[0] is None]
    if faltantes:
        return Decisao("FALTA_INFORMACAO", "faltam atributos decisivos no pedido", faltantes=faltantes)
    materiais = [c for c in candidatos if c.tipo_registro == "MATERIAL" and c.status == "ATIVO"]
    comparacoes = [comparar(spec, decisivos, c) for c in materiais]
    mesmos = [c for c in comparacoes if c.julgamento == "MESMO"]
    insuficientes = [c for c in comparacoes if c.julgamento == "INSUFICIENTE"]
    avisos = [] if busca_completa else ["busca incompleta: nem todos os modos de busca responderam"]

    def _d(saida: Saida, motivo: str, codigo: str | None = None) -> Decisao:
        return Decisao(saida, motivo, codigo=codigo, comparacoes=comparacoes, avisos=avisos)

    if len(mesmos) == 1 and busca_completa:
        return _d("JA_EXISTE", "um material ATIVO coincide em todos os atributos decisivos", mesmos[0].chave)
    if len(mesmos) == 1:
        return _d('POSSIVEL_DUPLICATA', 'busca incompleta: unicidade não comprovada')
    if len(mesmos) > 1:
        return _d("POSSIVEL_DUPLICATA", "mais de um material ATIVO coincide: possível duplicidade na base")
    if insuficientes:
        return _d("POSSIVEL_DUPLICATA", "há candidato próximo sem evidência suficiente")
    if not busca_completa:
        return _d("POSSIVEL_DUPLICATA", "busca incompleta: não é possível afirmar que o item é novo")
    return _d("ITEM_NOVO", "especificação suficiente e nenhum material com os mesmos atributos decisivos")
