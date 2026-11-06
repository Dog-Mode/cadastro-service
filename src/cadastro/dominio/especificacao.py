"""Structured request (contract 4a) plus the internal fields this service needs.

Extra fields beyond the contract (`substantivo`, `unidade`, `ncm`, `descricao_padrao`, `enriquecido`,
`evidencias`) are internal; consumers of the contract ignore unknown fields.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

EstadoAtributo = Literal[
    "confirmado",
    "nao_informado",
    "nao_encontrado",
    "nao_se_aplica",
    "conflitante",
    "proposto_aguardando_validacao",
]
ESTADOS_COM_VALOR = frozenset({"confirmado", "proposto_aguardando_validacao"})

ModoAtributo = Literal["informado_pelo_solicitante", "extraido", "inferido_de_norma"]
MetodoEvidencia = Literal[
    "extraido", "inferido_de_norma", "informado_pelo_solicitante", "copiado_da_base"
]
# CADASTRISTA: a value set by the cadastrista, always with the document she relied on (plan D25).
TipoFonte = Literal["PEDIDO", "ANEXO", "PDM", "BASE", "CATALOGO_FABRICANTE", "NORMA", "CA_MTE", "CADASTRISTA"]
Caminho = Literal["NORMAL", "FORA_DO_PDM"]


class Fonte(BaseModel):
    """Where a value came from (one evidence record per value)."""

    tipo: TipoFonte
    documento: str
    dominio: str | None = None
    variante_descrita: str | None = None
    localizacao: str | None = None
    versao_data: str | None = None


class Evidencia(BaseModel):
    """Evidence for one attribute value."""

    fonte: Fonte
    metodo: MetodoEvidencia
    valor_original: str | None = None
    aprovador: str | None = None


class Valor(BaseModel):
    """A value kept with its original spelling."""

    original: str | None = None
    normalizado: str | None = None


class AtributoEspec(BaseModel):
    """One PDM attribute of the request."""

    atributo: str
    valor_original: str | None = None
    valor_normalizado: str | None = None
    estado: EstadoAtributo
    obrigatorio: bool
    modo: ModoAtributo | None = None
    trecho_origem: str | None = None
    enriquecido: bool = False
    evidencias: list[Evidencia] = Field(default_factory=list)

    @property
    def tem_valor(self) -> bool:
        """True when the attribute holds a value that counts as filled."""
        return self.estado in ESTADOS_COM_VALOR and bool(self.valor_normalizado)


class Transformacao(BaseModel):
    """One normalization step with the rule that justified it."""

    campo: str
    original: str
    normalizado: str
    regra: str


class Especificacao(BaseModel):
    """Structured request (contract 4a)."""

    pedido_id: str
    caminho: Caminho
    id_pdm: str | None = None
    substantivo: str | None = None
    familia_fora_pdm: str | None = None
    texto_original: str
    texto_normalizado: str
    fabricante: Valor | None = None
    referencia_fabricante: Valor | None = None
    atributos: list[AtributoEspec] = Field(default_factory=list)
    fora_da_identidade: dict[str, Any] = Field(default_factory=dict)
    transformacoes: list[Transformacao] = Field(default_factory=list)
    unidade: str | None = None
    ncm: str | None = None
    descricao_padrao: str | None = None
    pdm_pendente: bool = False

    def atributo(self, nome: str) -> AtributoEspec | None:
        """Return the attribute with that PDM name, if present."""
        return next((a for a in self.atributos if a.atributo == nome), None)

    def valor(self, nome: str) -> str | None:
        """Normalized value of an attribute that holds one."""
        a = self.atributo(nome)
        return a.valor_normalizado if a and a.tem_valor else None
