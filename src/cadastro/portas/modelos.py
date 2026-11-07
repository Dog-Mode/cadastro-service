"""Messages exchanged with the worker-service (proposed contracts 4b and 4c in the parent ``contracts/``).

Unknown fields from the provider are ignored, so additive changes on its side never break us.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from cadastro.dominio.especificacao import Especificacao, Fonte, MetodoEvidencia

TipoMatch = Literal["EXATA_REFERENCIA", "EXATA_TEXTO", "PALAVRAS_CHAVE", "SEMANTICA"]
ModoBusca = Literal["EXATA", "PALAVRAS_CHAVE", "SEMANTICA"]


class _Tolerante(BaseModel):
    model_config = ConfigDict(extra="ignore")


class RequisicaoBusca(_Tolerante):
    """Input of ``POST /v1/busca/similares``."""

    especificacao: Especificacao
    escopo: list[Literal["BASE", "PEDIDOS_ABERTOS"]] = Field(default_factory=lambda: ["BASE"])
    status_material: list[Literal["ATIVO", "BLOQUEADO", "OBSOLETO"]] = Field(default_factory=lambda: ["ATIVO"])
    excluir_chaves: list[str] = Field(default_factory=list)
    limite: int = Field(default=10, ge=1, le=50)


class CandidatoBusca(_Tolerante):
    """One candidate: key, score (ordering only) and how it matched."""

    tipo_registro: Literal["MATERIAL", "PEDIDO"]
    chave: str
    score: float = Field(ge=0, le=1)
    tipos_match: list[TipoMatch]
    trecho: str | None = None


class RespostaBusca(_Tolerante):
    """Output of the similar search."""

    busca_completa: bool
    candidatos: list[CandidatoBusca] = Field(default_factory=list)
    modos_executados: list[ModoBusca] = Field(default_factory=list)
    versao_indice: str | None = None


class RequisicaoExemplos(_Tolerante):
    """Input of ``POST /v1/busca/exemplos``."""

    id_pdm: str
    texto_normalizado: str
    limite: int = Field(default=3, ge=1, le=10)
    excluir_chaves: list[str] = Field(default_factory=list)


class Exemplo(_Tolerante):
    """A registered material used as an example in the extraction prompt."""

    codigo: str
    descricao_padrao: str


class RequisicaoEnriquecimento(_Tolerante):
    """Input of ``POST /v1/enriquecimentos``."""

    pedido_id: str | None = None
    codigo: str | None = None
    id_pdm: str
    fabricante: str | None = None
    referencia_fabricante: str | None = None
    atributos_faltantes: list[str]
    valores_permitidos: dict[str, list[str]] = Field(default_factory=dict)
    anexo: dict[str, str] | None = None
    registro_real: bool = False


class ResultadoEnriquecimento(_Tolerante):
    """One value found by the enrichment, with its source."""

    atributo: str
    valor: str
    valor_original: str | None = None
    fonte: Fonte
    metodo: MetodoEvidencia
    part_number_exato: bool = False
    status: Literal["ACEITO", "REJEITADO"]
    motivo_rejeicao: str | None = None


class RespostaEnriquecimento(_Tolerante):
    """Output of the enrichment."""

    resultados: list[ResultadoEnriquecimento] = Field(default_factory=list)
    nao_encontrados: list[str] = Field(default_factory=list)
