"""Application factory."""

import logging

from fastapi import FastAPI

from cadastro.api import saude
from cadastro.api.erros import registrar_handlers
from cadastro.settings import Settings

logger = logging.getLogger(__name__)


def create_app(settings: Settings) -> FastAPI:
    """Build the FastAPI app.

    Args:
        settings: Validated settings; tests pass their own instead of reading the environment.

    Returns:
        The configured application.
    """
    app = FastAPI(title="cadastro-service", version="0.1.0")
    app.state.settings = settings
    registrar_handlers(app)
    app.include_router(saude.router)
    return app
