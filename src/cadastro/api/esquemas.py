"""Request bodies of the API (validated by FastAPI; extra fields rejected)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Corpo(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Anexo(_Corpo):
    """Attachment sent with a request."""

    tipo: Literal["FICHA TECNICA", "CATALOGO FORNECEDOR"]
    conteudo: str = Field(min_length=1, max_length=20000)


class NovoPedido(_Corpo):
    """``POST /v1/pedidos``."""

    canal: Literal["PORTAL", "EMAIL", "PLANILHA"]
    texto: str = Field(min_length=1, max_length=5000)
    anexo: Anexo | None = None
    centro: str | None = Field(default=None, max_length=100)
    urgencia: Literal["NORMAL", "ALTA", "EMERGENCIAL"] | None = None


class Resposta(_Corpo):
    """``POST /v1/pedidos/{id}/respostas``: an answer, or "não sei"."""

    resposta: str | None = Field(default=None, max_length=2000)
    nao_sei: bool = False
    atributo: str | None = None


class Motivo(_Corpo):
    """Reason for a status change."""

    motivo: str = Field(min_length=1, max_length=1000)


class Resolucao(_Corpo):
    """``POST /v1/pedidos/{id}/resolucoes`` by the cadastrista."""

    acao: Literal["USAR_CODIGO", "TRATAR_COMO_NOVO", "DEVOLVER", "REPROCESSAR"]
    codigo: str | None = None
    pergunta: str | None = Field(default=None, max_length=2000)
    justificativa: str = Field(min_length=1, max_length=1000)


class ValorAprovado(_Corpo):
    """One attribute value approved (or corrected, with its source) by the cadastrista."""

    atributo: str
    valor: str
    fonte_documento: str | None = Field(
        default=None, max_length=500,
        description="Required when the value is new or differs from the specification.",
    )


class NovoMaterial(_Corpo):
    """``POST /v1/materiais``: creates a material from a request in the queue."""

    pedido_id: str
    atributos: list[ValorAprovado] = Field(default_factory=list)
    rejeitar: list[str] = Field(default_factory=list, description="Proposed values rejected by the cadastrista")
    unidade: str
    ncm: str
    fabricante: str | None = None
    referencia_fabricante: str | None = None
    pdm_pendente: bool = False
    descricao: str | None = Field(default=None, max_length=1000, description="Only for PDM PENDENTE items")
    justificativa: str | None = Field(default=None, max_length=1000)


class AplicarProposta(_Corpo):
    """``PUT /v1/materiais/{codigo}``: applies an approved proposal."""

    proposta_id: int
    versao_material: int


class NovaEquivalencia(_Corpo):
    """``POST /v1/equivalencias``: a link, never a merge (PDM rule 13)."""

    codigo_a: str
    codigo_b: str
    tipo: Literal["EQUIVALENTE_MARCA", "SUBSTITUICAO_APROVADA"]
    condicoes: str | None = Field(default=None, max_length=1000)
    evidencia: dict = Field(default_factory=dict)


class Justificativa(_Corpo):
    """Decision on a proposal."""

    justificativa: str = Field(min_length=1, max_length=1000)


class NovoLote(_Corpo):
    """``POST /v1/saneamento/lotes``: one PDM class or a list of codes."""

    id_pdm: str | None = None
    codigos: list[str] | None = Field(default=None, max_length=50)
    limite: int = 20
