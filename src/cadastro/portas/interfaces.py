"""Ports to the worker-service. The pipeline depends only on these protocols."""

from typing import Protocol

from cadastro.portas.modelos import (
    Exemplo,
    RequisicaoBusca,
    RequisicaoEnriquecimento,
    RequisicaoExemplos,
    RespostaBusca,
    RespostaEnriquecimento,
)


class PortaBusca(Protocol):
    """Similar search and examples (RAG)."""

    async def similares(self, req: RequisicaoBusca, traceparent: str | None = None) -> RespostaBusca:
        """Candidates for a structured request; never raises (degrades to an incomplete search)."""
        ...

    async def exemplos(self, req: RequisicaoExemplos, traceparent: str | None = None) -> list[Exemplo]:
        """Examples for the extraction prompt; never raises (degrades to no examples)."""
        ...


class PortaEnriquecimento(Protocol):
    """Enrichment from external sources."""

    async def enriquecer(
        self, req: RequisicaoEnriquecimento, traceparent: str | None = None
    ) -> RespostaEnriquecimento:
        """Values with their sources; never raises (degrades to nothing found)."""
        ...
