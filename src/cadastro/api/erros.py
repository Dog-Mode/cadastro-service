"""Error shape of the API and the handlers that enforce it.

Every error answers ``{"erro": {"codigo", "mensagem", "detalhes"}}``. Messages are generic: an
exception string or stack trace never reaches the client.
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class ErroApi(Exception):
    """Business error with an HTTP status and a stable code."""

    def __init__(
        self,
        status: int,
        codigo: str,
        mensagem: str,
        detalhes: list[dict[str, Any]] | None = None,
    ) -> None:
        """Build the error.

        Args:
            status: HTTP status code.
            codigo: Stable machine-readable code.
            mensagem: Generic human-readable message.
            detalhes: Optional structured details (e.g. failed validation rules).
        """
        super().__init__(codigo)
        self.status = status
        self.codigo = codigo
        self.mensagem = mensagem
        self.detalhes = detalhes or []


def _corpo(codigo: str, mensagem: str, detalhes: list[dict[str, Any]] | None = None) -> dict:
    return {"erro": {"codigo": codigo, "mensagem": mensagem, "detalhes": detalhes or []}}


_HTTP_CODIGOS = {
    401: ("NAO_AUTENTICADO", "Requisição não autorizada"),
    403: ("PROIBIDO", "Perfil sem permissão"),
    404: ("NAO_ENCONTRADO", "Recurso não encontrado"),
    405: ("METODO_NAO_SUPORTADO", "Método não suportado"),
}


def registrar_handlers(app: FastAPI) -> None:
    """Install the error handlers on the app.

    Args:
        app: The FastAPI application.
    """

    @app.exception_handler(ErroApi)
    async def _erro_api(_: Request, exc: ErroApi) -> JSONResponse:
        return JSONResponse(_corpo(exc.codigo, exc.mensagem, exc.detalhes), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _entrada(_: Request, exc: RequestValidationError) -> JSONResponse:
        detalhes = [
            {"campo": ".".join(str(p) for p in err.get("loc", ())), "motivo": err.get("msg", "")}
            for err in exc.errors()
        ]
        return JSONResponse(
            _corpo("ENTRADA_INVALIDA", "Entrada inválida", detalhes), status_code=422
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        codigo, mensagem = _HTTP_CODIGOS.get(exc.status_code, ("ERRO_HTTP", "Erro na requisição"))
        return JSONResponse(_corpo(codigo, mensagem), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _inesperado(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Unhandled error on %s %s: %s", request.method, request.url.path, exc, exc_info=exc
        )
        return JSONResponse(_corpo("ERRO_INTERNO", "Erro interno"), status_code=500)
