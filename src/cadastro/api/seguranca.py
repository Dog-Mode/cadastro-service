"""Internal token and forwarded identity (plan D6, D14, D19).

Order matters: the internal token is checked first, and only then are the identity headers read.
The gateway removes or overwrites ``X-User-Id``/``X-User-Role`` sent by clients, so these headers
are trusted only on requests that carry the internal token.
"""

import hmac
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Depends, Header, Request

from cadastro.api.erros import ErroApi

logger = logging.getLogger(__name__)

PAPEL_SOLICITANTE = "solicitante"
PAPEL_CADASTRISTA = "cadastrista"
PAPEL_SERVICO = "servico"
_PAPEIS = frozenset({PAPEL_SOLICITANTE, PAPEL_CADASTRISTA, PAPEL_SERVICO})
# Only this service may use the technical role, and only on the outbox routes.
SERVICOS_PERMITIDOS = frozenset({"worker-service"})


@dataclass(frozen=True)
class Identidade:
    """Caller identity as forwarded by the gateway or declared by an internal service."""

    papel: str
    usuario_id: str | None = None
    servico: str | None = None


async def exigir_token_interno(
    request: Request, x_internal_token: str | None = Header(default=None)
) -> None:
    """Reject the request unless it carries the shared internal token.

    Args:
        request: Current request (gives access to the settings).
        x_internal_token: Value of ``X-Internal-Token``.

    Raises:
        ErroApi: 401 when the token is missing or different.
    """
    esperado = request.app.state.settings.internal_service_token.get_secret_value()
    recebido = x_internal_token or ""
    if not hmac.compare_digest(recebido.encode(), esperado.encode()):
        logger.warning("Rejected request without a valid internal token on %s", request.url.path)
        raise ErroApi(401, "TOKEN_INTERNO_INVALIDO", "Requisição não autorizada")


async def obter_identidade(
    _: None = Depends(exigir_token_interno),
    x_user_id: str | None = Header(default=None),
    x_user_role: str | None = Header(default=None),
    x_service_name: str | None = Header(default=None),
) -> Identidade:
    """Read the caller identity after the internal token was accepted.

    Args:
        _: Result of the internal token check (forces it to run first).
        x_user_id: ``X-User-Id`` forwarded by the gateway.
        x_user_role: ``X-User-Role``: solicitante, cadastrista or servico.
        x_service_name: ``X-Service-Name``, required for the servico role.

    Returns:
        The caller identity.

    Raises:
        ErroApi: 401 without a valid role or user id; 403 for an unknown internal service.
    """
    papel = (x_user_role or "").strip().lower()
    if papel not in _PAPEIS:
        raise ErroApi(401, "IDENTIDADE_AUSENTE", "Requisição não autorizada")
    if papel == PAPEL_SERVICO:
        servico = (x_service_name or "").strip()
        if servico not in SERVICOS_PERMITIDOS:
            raise ErroApi(403, "SERVICO_NAO_PERMITIDO", "Perfil sem permissão")
        return Identidade(papel=papel, servico=servico)
    usuario = (x_user_id or "").strip()
    if not usuario:
        raise ErroApi(401, "IDENTIDADE_AUSENTE", "Requisição não autorizada")
    return Identidade(papel=papel, usuario_id=usuario)


def exigir_papel(*papeis: str) -> Callable[..., Awaitable[Identidade]]:
    """Build a dependency that accepts only the given roles.

    Args:
        *papeis: Roles allowed on the route.

    Returns:
        A FastAPI dependency returning the caller identity.
    """
    permitidos = frozenset(papeis)

    async def _dependencia(identidade: Identidade = Depends(obter_identidade)) -> Identidade:
        if identidade.papel not in permitidos:
            raise ErroApi(403, "PROIBIDO", "Perfil sem permissão")
        return identidade

    return _dependencia
