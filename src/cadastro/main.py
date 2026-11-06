"""Process entry point: ``uv run cadastro-service``."""

import asyncio
import logging
import sys

import uvicorn

from cadastro.app import create_app
from cadastro.settings import ConfiguracaoInvalida, carregar_settings, separar_bind

logger = logging.getLogger(__name__)


def run() -> None:
    """Load the settings, build the app and serve it; exit 1 with a clear message if misconfigured."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = carregar_settings()
        host, porta = separar_bind(settings.cadastro_bind_addr)
    except ConfiguracaoInvalida as e:
        logger.critical("%s", e)
        sys.exit(1)
    logging.getLogger().setLevel(settings.log_level.upper())
    if sys.platform == "win32":
        # psycopg's async driver needs the selector loop; Windows defaults to Proactor.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    uvicorn.run(create_app(settings), host=host, port=porta, log_level=settings.log_level.lower())


if __name__ == "__main__":
    run()
