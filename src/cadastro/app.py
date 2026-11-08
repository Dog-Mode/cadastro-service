"""Application factory."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from cadastro.store.snapshot import SnapshotStore as AsyncConnectionPool

from cadastro.api import rotas, saude
from cadastro.api.erros import registrar_handlers
from cadastro.llm.cliente import ClienteAnthropic, ClienteLLM
from cadastro.normaliza.classe import HeuristicaClasse
from cadastro.orquestrador.pipeline import Contexto
from cadastro.orquestrador.worker import loop_worker
from cadastro.pdm.modelo import carregar_pdm
from cadastro.pdm.consulta import ConsultaPdm, semantic_factory
from cadastro.portas import Portas, criar_portas
from cadastro.settings import Settings
from cadastro.store.snapshot import SnapshotStore
from cadastro.validacao.allowlist import carregar_allowlist

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings,
    pool: AsyncConnectionPool | None = None,
    portas: Portas | None = None,
    llm: ClienteLLM | None = None,
) -> FastAPI:
    """Build the FastAPI app.

    Args:
        settings: Validated settings; tests pass their own instead of reading the environment.
        pool: Ready pool (tests); when omitted the app loads the configured durable snapshot.
        portas: Search/enrichment ports (tests); when omitted, built from the settings.
        llm: LLM client (tests use the fake); when omitted, the Anthropic client.

    Returns:
        The configured application.
    """

    @asynccontextmanager
    async def _ciclo(app: FastAPI) -> AsyncIterator[None]:
        proprio = pool is None
        app.state.pool = pool or SnapshotStore.from_uri(settings.cadastro_storage_uri)
        app.state.portas = portas or criar_portas(settings, app.state.pool)
        async with app.state.pool.connection() as conn:
            pdm = await carregar_pdm(conn)
        app.state.consulta_pdm = await asyncio.to_thread(ConsultaPdm, pdm, semantic_factory(
            settings.cadastro_pdm_semantic_model, settings.cadastro_pdm_semantic_revision,
            settings.cadastro_pdm_semantic_device, settings.cadastro_pdm_semantic_query_prompt))
        await asyncio.to_thread(app.state.consulta_pdm.warm)
        app.state.ctx = Contexto(
            pool=app.state.pool, settings=settings, pdm=pdm, heuristica=HeuristicaClasse(pdm),
            llm=app.state.llm, portas=app.state.portas, allowlist=app.state.allowlist,
        )
        tarefa = (
            asyncio.create_task(loop_worker(app.state.ctx, settings.cadastro_worker_intervalo_s))
            if settings.cadastro_worker_ativo else None
        )
        try:
            yield
        finally:
            if tarefa:
                tarefa.cancel()
                try:
                    await tarefa
                except asyncio.CancelledError:
                    logger.info("Worker task cancelled on shutdown")
            if portas is None:
                await app.state.portas.fechar()
            if proprio:
                await app.state.pool.close()

    app = FastAPI(title="cadastro-service", version="0.1.0", lifespan=_ciclo)
    app.state.settings = settings
    app.state.pool = pool
    app.state.portas = portas
    app.state.allowlist = carregar_allowlist(settings.allowlist_dominios_path)
    app.state.llm = llm or ClienteAnthropic(
        settings.anthropic_api_key.get_secret_value(), settings.cadastro_llm_timeout_s
    )
    registrar_handlers(app)
    app.include_router(saude.router)
    app.include_router(rotas.router)
    return app
