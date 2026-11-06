"""Application factory."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from psycopg_pool import AsyncConnectionPool

from cadastro.api import saude
from cadastro.api.erros import registrar_handlers
from cadastro.settings import Settings
from cadastro.store.db import aplicar_migracoes, criar_pool

logger = logging.getLogger(__name__)


def create_app(settings: Settings, pool: AsyncConnectionPool | None = None) -> FastAPI:
    """Build the FastAPI app.

    Args:
        settings: Validated settings; tests pass their own instead of reading the environment.
        pool: Ready pool (tests); when omitted the app opens one at startup and applies migrations.

    Returns:
        The configured application.
    """

    @asynccontextmanager
    async def _ciclo(app: FastAPI) -> AsyncIterator[None]:
        proprio = pool is None
        app.state.pool = pool or await criar_pool(settings.cadastro_database_url.get_secret_value())
        if proprio:
            async with app.state.pool.connection() as conn:
                await aplicar_migracoes(conn)
        try:
            yield
        finally:
            if proprio:
                await app.state.pool.close()

    app = FastAPI(title="cadastro-service", version="0.1.0", lifespan=_ciclo)
    app.state.settings = settings
    app.state.pool = pool
    registrar_handlers(app)
    app.include_router(saude.router)
    return app
