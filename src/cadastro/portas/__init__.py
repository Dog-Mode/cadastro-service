"""Native retrieval/enrichment modules, with optional legacy HTTP-provider compatibility."""

import logging
from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from cadastro.portas.http import ClienteBuscaHttp
from cadastro.portas.interfaces import PortaBusca, PortaEnriquecimento
from cadastro.pdm.modelo import Pdm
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


def criar_portas(settings: Settings, pool: AsyncConnectionPool, pdm: Pdm | None = None, llm=None) -> Portas:
    """Select the legacy HTTP provider or native modules over the current fixed PDM.

    Args:
        settings: Service settings.
        pool: This service's own authoritative data pool.
        pdm: Current fixed PDM loaded by the owning application.
        llm: Shared Claude adapter, injectable for credential-free verification.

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
    from cadastro.busca.local import BuscaLocal
    from cadastro.busca.repositorio import RepositorioLeitura
    from cadastro.busca.s3 import FonteS3
    from cadastro.enriquecimento.agente import EnriquecimentoLocal
    from cadastro.enriquecimento.fontes import FontesExternas
    from cadastro.pdm.consulta import semantic_factory
    from cadastro.validacao.allowlist import carregar_allowlist

    s3 = FonteS3(settings.cadastro_busca_s3_vigente, settings.cadastro_busca_s3_novos) if settings.cadastro_busca_s3_vigente else None
    repository = RepositorioLeitura(pool, s3)
    factory = None
    if settings.cadastro_busca_backend == 'neural':
        factory = semantic_factory(settings.cadastro_pdm_semantic_model,
            settings.cadastro_pdm_semantic_revision, settings.cadastro_pdm_semantic_device,
            settings.cadastro_pdm_semantic_query_prompt)
        if factory is None:
            def factory(_docs):
                raise RuntimeError('Neural backend selected without cached model configuration')
    logger.info('Using native retrieval backend=%s and bounded Claude enrichment', settings.cadastro_busca_backend)
    sources = FontesExternas(settings.cadastro_enriquece_fontes_path,
                            carregar_allowlist(settings.allowlist_dominios_path))
    return Portas(busca=BuscaLocal(repository, factory, settings.busca_timeout_s),
        enriquecimento=EnriquecimentoLocal(repository, pdm or Pdm({}, frozenset()), llm,
            settings.cadastro_llm_model_enriquece, sources, settings.enriquece_timeout_s,
            settings.cadastro_enriquece_max_passos, settings.cadastro_enriquece_auditoria,
            secrets=(settings.anthropic_api_key.get_secret_value(),
                     settings.internal_service_token.get_secret_value(),
                     settings.cadastro_database_url.get_secret_value())))
