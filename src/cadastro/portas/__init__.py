"""Ports to the worker-service: HTTP client when configured, local stub otherwise."""

import logging
from dataclasses import dataclass

from cadastro.store.snapshot import SnapshotStore as AsyncConnectionPool

from cadastro.portas.http import ClienteBuscaHttp
from cadastro.portas.interfaces import PortaBusca, PortaEnriquecimento
from cadastro.portas.stub import StubEnriquecimento
from cadastro.portas.rag import RagBusca
from cadastro.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class Portas:
    """Search and enrichment ports used by the pipeline."""

    busca: PortaBusca
    enriquecimento: PortaEnriquecimento
    cliente_http: ClienteBuscaHttp | None = None

    async def fechar(self) -> None:
        """Release the HTTP client, if any."""
        if self.cliente_http:
            await self.cliente_http.fechar()


def criar_portas(settings: Settings, pool: AsyncConnectionPool) -> Portas:
    """Pick the HTTP client when ``BUSCA_SERVICE_URL`` is set, the local stub otherwise.

    Args:
        settings: Service settings.
        pool: This service's pool (used only by the stub).

    Returns:
        The ports.
    """
    if settings.busca_service_url.strip():
        cliente = ClienteBuscaHttp(
            settings.busca_service_url,
            settings.internal_service_token.get_secret_value(),
            settings.busca_timeout_s,
            settings.enriquece_timeout_s,
        )
        logger.info("Using the worker-service at its configured URL")
        return Portas(busca=cliente, enriquecimento=cliente, cliente_http=cliente)
    logger.warning(
        "Using Rag-Tools BM25/LSA/RRF over owned materials; external enrichment unavailable"
    )
    return Portas(busca=RagBusca(pool), enriquecimento=StubEnriquecimento())
