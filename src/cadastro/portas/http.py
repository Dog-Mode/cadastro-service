"""HTTP client for the worker-service: timeout, internal token, traceparent, retry with backoff.

Every call degrades instead of failing the pipeline: a failed search is reported as incomplete (so
DECIDE never answers ITEM_NOVO), failed examples are empty, a failed enrichment finds nothing.
"""

import asyncio
import logging
from typing import Any

import httpx

from cadastro.portas.modelos import (
    Exemplo,
    RequisicaoBusca,
    RequisicaoEnriquecimento,
    RequisicaoExemplos,
    RespostaBusca,
    RespostaEnriquecimento,
)

logger = logging.getLogger(__name__)

_TENTATIVAS = 3  # first call + 2 retries; every worker-service call here is read-only
_BACKOFF_S = 0.2


class ClienteBuscaHttp:
    """Implements :class:`PortaBusca` and :class:`PortaEnriquecimento` over HTTP."""

    def __init__(
        self,
        base_url: str,
        token_interno: str,
        timeout_busca_s: float,
        timeout_enriquece_s: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Create the client (one per process; reuse it).

        Args:
            base_url: ``BUSCA_SERVICE_URL``.
            token_interno: Value sent in ``X-Internal-Token``.
            timeout_busca_s: Timeout for search and examples.
            timeout_enriquece_s: Timeout for enrichment.
            transport: Test transport.
        """
        self._timeout_busca = timeout_busca_s
        self._timeout_enriquece = timeout_enriquece_s
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"X-Internal-Token": token_interno},
            transport=transport,
        )

    async def fechar(self) -> None:
        """Close the connection pool."""
        await self._http.aclose()

    async def _post(self, rota: str, corpo: dict[str, Any], timeout: float, traceparent: str | None) -> dict | None:
        headers = {"traceparent": traceparent} if traceparent else {}
        for tentativa in range(1, _TENTATIVAS + 1):
            try:
                resposta = await self._http.post(rota, json=corpo, timeout=timeout, headers=headers)
                if resposta.status_code < 500:
                    resposta.raise_for_status()
                    return resposta.json()
                logger.warning("worker-service %s answered %d (attempt %d)", rota, resposta.status_code, tentativa)
            except httpx.HTTPStatusError as e:
                logger.error("worker-service %s rejected the request: %d", rota, e.response.status_code)
                return None
            except (httpx.TransportError, ValueError) as e:
                logger.warning("worker-service %s failed (attempt %d): %s", rota, tentativa, e)
            if tentativa < _TENTATIVAS:
                await asyncio.sleep(_BACKOFF_S * 2 ** (tentativa - 1))
        logger.error("worker-service %s unavailable after %d attempts", rota, _TENTATIVAS)
        return None

    async def similares(self, req: RequisicaoBusca, traceparent: str | None = None) -> RespostaBusca:
        """Similar search; on failure returns an incomplete search with no candidates."""
        dados = await self._post("/v1/busca/similares", req.model_dump(mode="json"), self._timeout_busca, traceparent)
        if dados is None:
            return RespostaBusca(busca_completa=False)
        try:
            return RespostaBusca.model_validate(dados)
        except ValueError as e:
            logger.error("Invalid search response from worker-service: %s", e)
            return RespostaBusca(busca_completa=False)

    async def exemplos(self, req: RequisicaoExemplos, traceparent: str | None = None) -> list[Exemplo]:
        """Examples for the prompt; on failure returns none."""
        dados = await self._post("/v1/busca/exemplos", req.model_dump(mode="json"), self._timeout_busca, traceparent)
        try:
            return [Exemplo.model_validate(e) for e in (dados or {}).get("exemplos", [])]
        except ValueError as e:
            logger.error("Invalid examples response from worker-service: %s", e)
            return []

    async def enriquecer(
        self, req: RequisicaoEnriquecimento, traceparent: str | None = None
    ) -> RespostaEnriquecimento:
        """Enrichment; on failure every requested attribute is reported as not found."""
        dados = await self._post(
            "/v1/enriquecimentos", req.model_dump(mode="json"), self._timeout_enriquece, traceparent
        )
        vazio = RespostaEnriquecimento(nao_encontrados=list(req.atributos_faltantes))
        if dados is None:
            return vazio
        try:
            return RespostaEnriquecimento.model_validate(dados)
        except ValueError as e:
            logger.error("Invalid enrichment response from worker-service: %s", e)
            return vazio
